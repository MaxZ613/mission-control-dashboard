import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState, type KeyboardEvent, type SyntheticEvent } from "react";
import { changeAgentsSettings, cleanLabel, PROJECT_HASH_RX, type RunClass } from "@/api/agents";
import { ApiError } from "@/api/client";
import { invalidateAgentsQueries } from "@/api/useSource";
import { Button } from "@/ui";
import { Private, usePrivacy } from "../privacy";
import styles from "./Agents.module.css";
import { kindName, ProjectLabel } from "./common";

/* A3b: how a run is named in the agents widgets: its title (the opt-in), its project (renamable at privacy off), and its
 * model line (an Antigravity run's class and assumed model when the source reports no model). */

/** `gemini-3.1-pro-preview` → `3.1 Pro`, `gemini-3.8-flash` → `3.8 Flash`; any other id as it is. */
export function shortModel(id: string): string {
  const match = /^gemini-(\d+(?:\.\d+)*)-([a-z][a-z0-9-]*?)(?:-preview)?$/.exec(id);
  if (match === null) return id;
  const words = (match[2] ?? "").split("-").map((w) => w.charAt(0).toUpperCase() + w.slice(1));
  return `${match[1] ?? ""} ${words.join(" ")}`;
}

const BASIS_TEXT = { assumed: "assumed", tier: "by tier" } as const;

export interface ModelFields {
  kind: string;
  model: string | null;
  run_class: RunClass | null;
  assumed_model: string | null;
  assumed_basis: "assumed" | "tier" | null;
}

/** The model a row shows: the reported one; for an Antigravity run without one, "orchestrator · 3.1 Pro (assumed)" (the
 * class left out with `omitClass`); else the agent's name. A stored "other" is no model (A6: usage that names none).
 * A3d: an enterprise-install run's model is followed by "· enterprise" (its badge shares Claude's initial). */
export function modelLine(run: ModelFields, { omitClass = false }: { omitClass?: boolean } = {}): string {
  if (run.model !== null && run.model !== "other")
    return run.kind === "claude-code-3p" ? `${run.model} · enterprise` : run.model;
  if (run.run_class !== null) {
    if (run.assumed_model === null) return run.run_class;
    const basis = run.assumed_basis === null ? "" : ` (${BASIS_TEXT[run.assumed_basis]})`;
    const model = `${shortModel(run.assumed_model)}${basis}`;
    return omitClass ? model : `${run.run_class} · ${model}`;
  }
  return run.model ?? kindName(run.kind);
}

/** The settings file exists but can't be read or trusted (fix round 2): the collector writes nothing over it. */
export const SETTINGS_UNREADABLE =
  "The agents settings file could not be read, so nothing was saved. If this keeps happening, delete " +
  "agents-settings.json in %LOCALAPPDATA%\\MissionControl\\agents (it clears every project name) and try again.";

/** What went wrong with a rename, as one fixed sentence (nothing from the answer is shown raw). */
export function renameProblem(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.error === "invalid label")
      return "That name is not allowed: use letters, digits, spaces and _ . -";
    if (error.error === "collector down") return "The collector is not running, so the name was not saved.";
    if (error.error === "settings unreadable") return SETTINGS_UNREADABLE;
    if (error.error === "invalid request") return "The change was not understood, so the name was not saved.";
    if (error.error === "collector unverified" || error.error === "unverified answer")
      return "The answer could not be verified, so the name may not have been saved.";
    if (error.error === "timeout") return "The collector did not answer in time.";
  }
  return "The name was not saved.";
}

/** Set or clear a project's label; then every agents answer is fetched again (they carry the name), the open run's
 * detail and the launched runs included (B9a: the B5/B6a follow-up; the detail used to wait up to 15 s for its poll). */
export function useRenameProject() {
  const client = useQueryClient();
  return async (projectHash: string, label: string | null): Promise<void> => {
    await changeAgentsSettings({ project_hash: projectHash, label });
    await invalidateAgentsQueries(client);
  };
}

interface RenameProps {
  projectHash: string;
  /** The name shown now (the label, or "#" + 6 hex when there is none). */
  current: string | null;
  /** Whether the project has a label to clear. */
  labelled: boolean;
  onClose: () => void;
}

/** The inline name box (one for the widgets and Settings): Enter or Save saves, Clear removes the name, Esc (in the
 * box) or Cancel closes it. A name the collector would refuse never leaves the box; a refusal is a fixed sentence under it. */
export function RenameBox({ projectHash, current, labelled, onClose }: RenameProps) {
  const rename = useRenameProject();
  const errorId = useId();
  const [text, setText] = useState(labelled && current !== null ? current : "");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const save = async (label: string | null) => {
    setBusy(true);
    setProblem(null);
    try {
      await rename(projectHash, label);
      onClose();
    } catch (error: unknown) {
      setProblem(renameProblem(error));
      setBusy(false);
    }
  };
  // Esc from any control in the box closes it (review R7); a surrounding dialog or menu stays open
  const escape = (event: KeyboardEvent): void => {
    if (event.key === "Escape" && !busy) {
      event.stopPropagation();
      onClose();
    }
  };
  const submit = (event: SyntheticEvent): void => {
    event.preventDefault();
    const clean = cleanLabel(text);
    if (clean === null) {
      setProblem("Use 1 to 40 letters, digits, spaces and _ . -");
      return;
    }
    void save(clean);
  };
  return (
    <form className={styles["renameBox"]} aria-label="Rename project" onSubmit={submit} noValidate>
      <input
        className={styles["renameInput"]}
        aria-label="Project name"
        placeholder="Project name"
        value={text}
        maxLength={40}
        // eslint-disable-next-line jsx-a11y/no-autofocus -- the box opens on a click on the name: typing is next
        autoFocus
        autoComplete="off"
        spellCheck={false}
        disabled={busy}
        aria-invalid={problem !== null}
        aria-describedby={problem === null ? undefined : errorId}
        onChange={(event) => {
          setText(event.target.value);
          setProblem(null);
        }}
        onKeyDown={escape}
      />
      <Button type="submit" variant="primary" disabled={busy} onKeyDown={escape}>
        {busy ? "Saving…" : "Save"}
      </Button>
      {labelled && (
        <Button onClick={() => void save(null)} disabled={busy} onKeyDown={escape}>
          Clear
        </Button>
      )}
      <Button onClick={onClose} disabled={busy} onKeyDown={escape}>
        Cancel
      </Button>
      {problem !== null && (
        <span id={errorId} role="alert" className={styles["renameError"]}>
          {problem}
        </span>
      )}
    </form>
  );
}

/** The project's name; at privacy off, with a hash to rename it by, a button that opens the inline name box in its
 * place (focus goes back to the name when the box closes). */
export function ProjectName({
  project,
  masked,
  projectHash,
}: {
  project: string | null;
  masked: boolean;
  projectHash: string | null;
}) {
  const privacy = usePrivacy();
  const [editing, setEditing] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const refocus = useRef(false);
  useEffect(() => {
    if (!editing && refocus.current) {
      refocus.current = false;
      button.current?.focus();
    }
  }, [editing]);
  // only what the server named at privacy off (a masked or missing project is never a button, whatever else came)
  if (
    privacy !== "off" ||
    masked ||
    project === null ||
    projectHash === null ||
    !PROJECT_HASH_RX.test(projectHash)
  )
    return <ProjectLabel project={project} masked={masked} />;
  if (editing)
    return (
      <RenameBox
        projectHash={projectHash}
        current={project}
        labelled={!project.startsWith("#")}
        onClose={() => {
          refocus.current = true;
          setEditing(false);
        }}
      />
    );
  return (
    <button
      ref={button}
      type="button"
      className={styles["rename"]}
      title="Rename this project"
      aria-label={`Rename project ${project}`}
      onClick={() => {
        setEditing(true);
      }}
    >
      {project}
    </button>
  );
}

interface NamedRun extends ModelFields {
  project: string | null;
  project_masked: boolean;
  project_hash: string | null;
  title: string | null;
  agent_type?: string | null | undefined;
  link?: string | null | undefined;
}

/** Hand checks: how a subagent with no title is named: its agent type ("Explore", "general-purpose"), a user-defined
 * type (the server serves only "custom") as "Custom agent"; null when it is no subagent or the server sent no type. */
export function agentTypeName(run: {
  agent_type?: string | null | undefined;
  link?: string | null | undefined;
}) {
  if (run.link !== "subagent" || run.agent_type === null || run.agent_type === undefined) return null;
  return run.agent_type === "custom" ? "Custom agent" : run.agent_type;
}

/** A run's two lines: the title (when there is one) over the project, else the project over the model line. `prefix`
 * goes before the second line (a child's link: "subagent · "); `second` replaces the model line (attention: what it
 * waits for). */
export function RunNames({ run, prefix = "", second }: { run: NamedRun; prefix?: string; second?: string }) {
  const project = (
    <ProjectName project={run.project} masked={run.project_masked} projectHash={run.project_hash} />
  );
  // a child already says "subagent · " (its link): the class would say it twice
  const detail =
    second ?? modelLine(run, { omitClass: run.run_class !== null && prefix === `${run.run_class} · ` });
  // hand checks: a subagent without a title is named by its agent type, never by its parent's project again
  const typeName = run.title === null ? agentTypeName(run) : null;
  if (run.title !== null || typeName !== null) {
    return (
      <>
        <span className={styles["title"]}>
          {run.title !== null ? (
            <Private level="names">{run.title}</Private>
          ) : (
            // the server drops the type at full; masking here too covers the moment before its next answer
            <Private level="alias">{typeName ?? ""}</Private>
          )}
        </span>
        <span className={styles["sub"]}>
          {prefix}
          {project}
          {` · ${detail}`}
        </span>
      </>
    );
  }
  return (
    <>
      <span>{project}</span>
      <span className={styles["sub"]}>
        {prefix}
        {detail}
      </span>
    </>
  );
}
