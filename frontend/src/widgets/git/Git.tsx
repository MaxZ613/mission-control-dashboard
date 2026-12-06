import type { GitBody, GitProject, GitState } from "@/api/schemas";
import { Private } from "../privacy";
import type { WidgetProps } from "../types";
import styles from "./Git.module.css";

/** The card shows each project's PR titles from this height (grid rows) up; below it, the counts line only. */
export const TITLES_MIN_H = 6;
/** At most this many PR titles per project; the rest is "+ n more". */
export const MAX_TITLES = 3;

/** The fixed backend reasons, as short sentences. Each names nothing private, so they show at every privacy level. */
const GIT_ERROR_TEXT: Record<NonNullable<GitProject["error"]>, string> = {
  "not a repo": "Not a git repository",
  "git missing": "Git is not installed",
  timeout: "Git took too long to answer",
  failed: "Git could not read it",
  "unsafe config": "Skipped: its git config would run programs",
  "unsafe repo": "Skipped: the folder belongs to another user",
};

const PRS_REASON_TEXT: Record<NonNullable<GitProject["prs_reason"]>, string | null> = {
  "gh missing": "PRs: GitHub CLI not available",
  "no github remote": "PRs: no GitHub remote",
  "gh failed": "PRs: GitHub CLI could not list them",
  "not checked": null, // git itself failed: the error line says why (else NOT_CHECKED_IN_TIME below)
};

/** git answered but the fetch's time budget ran out before gh (the backend's Budget). */
const NOT_CHECKED_IN_TIME = "PRs: not checked this time (the repos were slow)";
/** The backend asks gh for at most this many (MAX_PRS); a full list may have more. */
const PR_LIMIT = 20;

const AGENTS_REASON_TEXT: Record<NonNullable<GitProject["agents_reason"]>, string> = {
  "agents off": "Agents: off",
  "none seen yet": "Agents: none seen yet",
  unavailable: "Agents: unavailable",
};

/** Why the list is empty (the projects list's reasons, `/api/projects`). */
const EMPTY_TEXT: Record<string, string> = {
  "agents off": "No projects: the agents service is off",
  "no launch repos": "No projects yet: add a launch repo on the Agents page",
  unreadable: "The projects list could not be read",
  unapproved: "No approved projects: approve the launch repos with Windows Hello",
  unverified: "Projects not verified yet: the collector is not answering",
};

const plural = (n: number, one: string, many = `${one}s`): string => `${String(n)} ${n === 1 ? one : many}`;

/** "↑ 2 ↓ 0" when there is an upstream; "no upstream" otherwise. */
function AheadBehind({ git }: { git: GitState }) {
  if (git.ahead === null || git.behind === null) return <span className={styles["muted"]}>no upstream</span>;
  return (
    <span
      className={`mono ${styles["arrows"] ?? ""}`}
      role="img"
      aria-label={`${String(git.ahead)} ahead, ${String(git.behind)} behind`}
    >
      <span aria-hidden="true" data-active={git.ahead > 0}>
        ↑{git.ahead}
      </span>{" "}
      <span aria-hidden="true" data-active={git.behind > 0}>
        ↓{git.behind}
      </span>
    </span>
  );
}

/** The working tree: one calm "clean" chip, or amber chips for changes and a red one for conflicts. */
function TreeChips({ git }: { git: GitState }) {
  const chips: { label: string; tone: "amber" | "red" }[] = [];
  if (git.conflicted > 0) chips.push({ label: plural(git.conflicted, "conflict"), tone: "red" });
  if (git.staged > 0) chips.push({ label: `${String(git.staged)} staged`, tone: "amber" });
  if (git.changed > 0) chips.push({ label: `${String(git.changed)} changed`, tone: "amber" });
  if (git.untracked > 0) chips.push({ label: `${String(git.untracked)} untracked`, tone: "amber" });
  if (chips.length === 0)
    return (
      <span className={styles["chip"]} data-tone="calm">
        clean
      </span>
    );
  return (
    <>
      {chips.map((chip) => (
        <span key={chip.label} className={`mono ${styles["chip"] ?? ""}`} data-tone={chip.tone}>
          {chip.label}
        </span>
      ))}
    </>
  );
}

function PullRequests({ project, showTitles }: { project: GitProject; showTitles: boolean }) {
  if (project.prs === null) {
    const text =
      project.prs_reason === null
        ? null
        : project.prs_reason === "not checked" && project.error === null
          ? NOT_CHECKED_IN_TIME
          : PRS_REASON_TEXT[project.prs_reason];
    return text === null ? null : <p className={styles["note"]}>{text}</p>;
  }
  const drafts = project.prs.filter((pr) => pr.draft).length;
  const open = project.prs.length;
  const summary =
    open === 0
      ? "PRs: none open"
      : `PRs: ${String(open)}${open >= PR_LIMIT ? "+" : ""} open${drafts > 0 ? ` · ${String(drafts)} draft` : ""}`;
  const listed = showTitles ? project.prs.slice(0, MAX_TITLES) : [];
  return (
    <>
      <p className={styles["line"]}>{summary}</p>
      {listed.length > 0 && (
        <ul className={styles["prs"]} aria-label="Open pull requests">
          {listed.map((pr) => (
            <li key={pr.number} className={styles["pr"]}>
              <span className={`mono ${styles["number"] ?? ""}`}>#{pr.number}</span>{" "}
              <Private level="names">{pr.title}</Private>
              {pr.draft && <span className={styles["draft"]}> draft</span>}
            </li>
          ))}
          {open > listed.length && (
            <li className={styles["more"]}>+ {plural(open - listed.length, "more", "more")}</li>
          )}
        </ul>
      )}
    </>
  );
}

function Agents({ project }: { project: GitProject }) {
  if (project.agents === null) {
    return project.agents_reason === null ? null : (
      <p className={styles["note"]}>{AGENTS_REASON_TEXT[project.agents_reason]}</p>
    );
  }
  const { running, waiting, idle } = project.agents;
  const parts = [
    running > 0 ? `${String(running)} running` : null,
    waiting > 0 ? `${String(waiting)} waiting on you` : null,
    idle > 0 ? `${String(idle)} idle` : null,
  ].filter((part): part is string => part !== null);
  return (
    <p className={styles["line"]} data-tone={waiting > 0 ? "waiting" : undefined}>
      {parts.length === 0 ? "Agents: none working" : `Agents: ${parts.join(" · ")}`}
    </p>
  );
}

function ProjectRow({ project, showTitles }: { project: GitProject; showTitles: boolean }) {
  const { git } = project;
  return (
    <li className={styles["project"]}>
      <div className={styles["top"]}>
        <span className={styles["name"]}>
          <Private level="names">{project.name}</Private>
        </span>
        {git !== null && <AheadBehind git={git} />}
      </div>
      {git === null ? (
        <p className={styles["note"]}>
          {project.error === null ? "Git could not read it" : GIT_ERROR_TEXT[project.error]}
        </p>
      ) : (
        <>
          <div className={styles["branchline"]}>
            <span className={`mono ${styles["branch"] ?? ""}`}>
              {git.detached || git.branch === null ? (
                "detached HEAD"
              ) : (
                <Private level="names">{git.branch}</Private>
              )}
            </span>
            <span className={styles["muted"]}>{plural(git.worktrees, "worktree")}</span>
          </div>
          <div className={styles["chips"]}>
            <TreeChips git={git} />
          </div>
        </>
      )}
      <PullRequests project={project} showTitles={showTitles} />
      <Agents project={project} />
    </li>
  );
}

/** The git and projects body (widget improvements W2): one row per Hello-approved launch repo. */
export function GitWidgetBody({ source, size }: WidgetProps<"git">) {
  const body: GitBody = source.data;
  if (body.projects.length === 0) {
    const text = body.reason === null ? undefined : EMPTY_TEXT[body.reason];
    return <p className={styles["empty"]}>{text ?? "No projects to show"}</p>;
  }
  const showTitles = size.h >= TITLES_MIN_H;
  return (
    <ul className={styles["list"]} aria-label="Projects">
      {body.projects.map((project) => (
        <ProjectRow key={project.id} project={project} showTitles={showTitles} />
      ))}
    </ul>
  );
}
