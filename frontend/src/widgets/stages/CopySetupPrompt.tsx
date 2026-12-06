import { useEffect, useRef, useState } from "react";
import { useSource } from "@/api/useSource";
import { Button } from "@/ui";
import styles from "./CopySetupPrompt.module.css";
import { alsoMissing, progressFileMissing, recordMissing } from "./setupMissing";
import { setupPrompt, type SetupMissing } from "./setupPrompt";

export const COPY_LABEL = "Copy setup prompt";
export const COPIED = "Copied";
export const NOT_COPIED = "Couldn't copy";
/** How long "Copied" or "Couldn't copy" stays beside the button. */
export const NOTE_MS = 2500;

/**
 * Brief wi-f: copies the setup prompt for the repo's own agent and says "Copied" or "Couldn't copy" for a moment, as
 * `agents/OpenSessionButton` does. The prompt itself never appears on screen. Shared by the Stage progress and the
 * Build and test health cards (the one cross-folder import the brief allows). wi-j1: the prompt asks only for what is
 * `missing` (`setupPrompt`). The cards use `ProjectSetupPrompt` below, which decides that per project.
 */
export function CopySetupPrompt({ missing }: { missing: SetupMissing }) {
  const [note, setNote] = useState("");
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      clearTimeout(timer.current);
    };
  }, []);
  const say = (text: string) => {
    if (!alive.current) return; // (review R5) a write that settles after unmount starts no timer
    setNote(text);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => {
      setNote("");
    }, NOTE_MS);
  };
  const copy = async () => {
    try {
      // a missing clipboard (an insecure context) throws here too, and is "Couldn't copy" as well
      await navigator.clipboard.writeText(setupPrompt(missing));
      say(COPIED);
    } catch {
      say(NOT_COPIED);
    }
  };
  return (
    <div className={styles["block"]}>
      <Button className={styles["button"] ?? ""} onClick={() => void copy()}>
        <svg
          viewBox="0 0 24 24"
          width="14"
          height="14"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          aria-hidden="true"
        >
          <rect x="8" y="8" width="12" height="12" rx="2" />
          <path d="M16 8V5a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h3" strokeLinecap="round" />
        </svg>
        {COPY_LABEL}
      </Button>
      <span role="status" className={styles["note"]}>
        {note}
      </span>
    </div>
  );
}

/** The card a button sits on: Stage progress is missing `docs/progress.md`, Build and test health the test-run record. */
export type OwnFile = Exclude<SetupMissing, "both">;

/**
 * Brief wi-k: the button of one project that is not set up, on either card. It reads the other card's source (listed
 * second in the card's `sources`) and copies the prompt for both files when that source confirms the same project
 * (matched by `id`) is missing the other file too; otherwise, while it loads, fails, is stale or does not list the
 * project, only the card's own file (`alsoMissing`). Mounted only for a project that is not set up, so a card with none
 * never polls the other route. The other source changes nothing else on the card: its frame (states, stale pill, meta)
 * follows the first source only (`Panel`), and only this copied text depends on it. The label stays "Copy setup prompt"
 * either way: it does not say which file it asks for.
 */
export function ProjectSetupPrompt({ own, projectId }: { own: OwnFile; projectId: string }) {
  return own === "progress" ? (
    <ProgressPrompt projectId={projectId} />
  ) : (
    <RecordPrompt projectId={projectId} />
  );
}

function ProgressPrompt({ projectId }: { projectId: string }) {
  const records = useSource("test-health");
  return <CopySetupPrompt missing={alsoMissing(records, projectId, recordMissing) ? "both" : "progress"} />;
}

function RecordPrompt({ projectId }: { projectId: string }) {
  const stages = useSource("stage-progress");
  return (
    <CopySetupPrompt missing={alsoMissing(stages, projectId, progressFileMissing) ? "both" : "record"} />
  );
}
