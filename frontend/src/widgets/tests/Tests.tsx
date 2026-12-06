import { useEffect, useId, useRef, useState } from "react";
import { TEST_SUITES, type TestHealthProject, type TestSuite, type TestSuiteName } from "@/api/schemas";
import { DASH, timeAgo } from "@/lib/format";
import { useSettings } from "@/settings";
import { useNow } from "../clock";
import { Private } from "../privacy";
import { ProjectSetupPrompt } from "../stages/CopySetupPrompt"; // wi-f: the one cross-folder import the brief allows
import type { WidgetProps } from "../types";
import { countsText, formatDuration } from "./format";
import styles from "./Tests.module.css";

const SUITE_LABEL: Record<TestSuiteName, string> = {
  pytest: "pytest",
  vitest: "Vitest",
  playwright: "Playwright",
};

type Tone = "green" | "red" | "amber" | "running";

/** The status dot of a suite: running beats the last result; a cut-short run is amber, a failed one red. */
export function suiteStatus(suite: TestSuite): { tone: Tone; label: string } {
  if (suite.running !== null) return { tone: "running", label: "running" };
  const last = suite.last;
  if (last === null) return { tone: "amber", label: "no result" };
  if (last.cut_short) return { tone: "amber", label: "cut short" };
  if ((last.failed ?? 0) > 0 || (last.errors ?? 0) > 0 || (last.exit ?? 0) !== 0)
    return { tone: "red", label: "failed" };
  return { tone: "green", label: "passed" };
}

/** Why there are no projects, in words (the projects list's fixed reasons; anything else gets the generic line). */
export function noProjectsText(reason: string | null): string {
  switch (reason) {
    case "no launch repos":
      return "Add a launch repo on the Agents page to see its test runs here.";
    case "unapproved":
    case "unverified":
      return "The projects list is not confirmed yet: approve your launch repos with Windows Hello.";
    case "agents off":
      return "The projects list needs the agents connection.";
    case "unreadable":
      return "The test records could not be read.";
    default:
      return "The projects list could not be read.";
  }
}

function FlakyChip({ suite, ids }: { suite: TestSuiteName; ids: readonly string[] }) {
  const [open, setOpen] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const wrap = useRef<HTMLSpanElement>(null);
  const listId = useId();
  useEffect(() => {
    if (!open) return undefined;
    const away = (event: PointerEvent) => {
      if (wrap.current !== null && !wrap.current.contains(event.target as Node)) setOpen(false);
    };
    // Escape from the chip or the list closes it and puts the focus back on the chip
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || wrap.current === null || !wrap.current.contains(document.activeElement))
        return;
      event.stopPropagation();
      setOpen(false);
      button.current?.focus();
    };
    document.addEventListener("pointerdown", away);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", away);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);
  return (
    <span className={styles["flakyWrap"]} ref={wrap}>
      <button
        ref={button}
        type="button"
        className={styles["chip"]}
        aria-expanded={open}
        aria-controls={listId}
        onClick={() => {
          setOpen((value) => !value);
        }}
      >
        flaky: {ids.length}
      </button>
      {open && (
        <div
          id={listId}
          role="region"
          aria-label={`Flaky ${SUITE_LABEL[suite]} tests`}
          className={styles["popover"]}
        >
          <ul className={styles["ids"]}>
            {ids.map((id) => (
              <li key={id} className="mono">
                {id}
              </li>
            ))}
          </ul>
        </div>
      )}
    </span>
  );
}

function SuiteRow({ name, suite, now }: { name: TestSuiteName; suite: TestSuite; now: number }) {
  const animate = useSettings((state) => state.animateNumbers);
  const status = suiteStatus(suite);
  const last = suite.last;
  const counts =
    last === null
      ? null
      : last.passed === null || last.failed === null || last.errors === null
        ? "no result"
        : countsText({ passed: last.passed, failed: last.failed, errors: last.errors });
  const when =
    suite.running !== null ? suite.running.started_at : (last?.finished_at ?? last?.started_at ?? null);
  return (
    <li className={styles["suite"]}>
      <div className={styles["line"]}>
        <span
          role="img"
          aria-label={status.label}
          className={styles["dot"]}
          data-tone={status.tone}
          data-animate={animate ? "on" : "off"}
        />
        <span className={styles["suiteName"]}>{SUITE_LABEL[name]}</span>
        <span className={`${styles["counts"] ?? ""} mono`}>
          {suite.running !== null
            ? counts === null
              ? "running"
              : `running · last: ${counts}`
            : (counts ?? DASH)}
        </span>
        <span className={`${styles["duration"] ?? ""} mono`}>
          {last?.duration_s === null || last?.duration_s === undefined
            ? DASH
            : formatDuration(last.duration_s)}
        </span>
        <span className={`${styles["ago"] ?? ""} mono`}>
          {when === null
            ? DASH
            : suite.running !== null
              ? `started ${timeAgo(when, now)}`
              : timeAgo(when, now)}
        </span>
      </div>
      {(suite.flaky.length > 0 || suite.cut_short_7d > 0) && (
        <div className={styles["extras"]}>
          {suite.flaky.length > 0 && <FlakyChip suite={name} ids={suite.flaky} />}
          {suite.cut_short_7d > 0 && (
            <span className={styles["muted"]}>cut short: {suite.cut_short_7d} this week</span>
          )}
        </div>
      )}
    </li>
  );
}

function ProjectBlock({ project, now }: { project: TestHealthProject; now: number }) {
  const suites = TEST_SUITES.flatMap((name) => {
    const suite = project.suites[name];
    return suite === null ? [] : [{ name, suite }];
  });
  return (
    <li className={styles["project"]}>
      <div className={styles["projectName"]}>
        <Private level="names">{project.name}</Private>
      </div>
      {project.error === "no project" ? (
        // wi-j1: a missing project folder is not a repo without a record
        <p className={styles["muted"]}>Project folder not found.</p>
      ) : project.error !== null ? (
        <p className={styles["muted"]}>The test record could not be read.</p>
      ) : suites.length === 0 && project.bad_lines > 0 ? (
        // wi-f review R1: a record whose every line was refused is a broken recorder, not an unset repo
        <p className={styles["muted"]}>The test record has lines that couldn&apos;t be read.</p>
      ) : suites.length === 0 && project.present ? (
        // wi-j1: the record file is there but empty: the recorder is set up, nothing has run yet
        <p className={styles["muted"]}>Recorder set up, no runs yet.</p>
      ) : suites.length === 0 ? (
        // wi-f: not set up (no record file); the main line says so, the old line and the file hint follow, then the fix
        <div className={styles["empty"]}>
          <p className={styles["unset"]}>Not set up</p>
          <p className={styles["muted"]}>No test runs recorded yet</p>
          <p className={styles["muted"]}>
            Runs are recorded in <code>.mc/test-runs.jsonl</code> at the repo&apos;s root.
          </p>
          <ProjectSetupPrompt own="record" projectId={project.id} />
        </div>
      ) : (
        <ul className={styles["suites"]} aria-label="Test suites">
          {suites.map(({ name, suite }) => (
            <SuiteRow key={name} name={name} suite={suite} now={now} />
          ))}
        </ul>
      )}
    </li>
  );
}

/** The Build and test health card's body (brief wi-d): per project, a line per suite. */
export function TestsBody({ source }: WidgetProps<"test-health">) {
  const now = useNow();
  const { projects, reason } = source.data;
  if (projects.length === 0) {
    return (
      <div className={styles["empty"]}>
        <p>No projects to report on</p>
        <p className={styles["muted"]}>{noProjectsText(reason)}</p>
      </div>
    );
  }
  return (
    <ul className={styles["projects"]} aria-label="Projects">
      {projects.map((project) => (
        <ProjectBlock key={project.id} project={project} now={now} />
      ))}
    </ul>
  );
}
