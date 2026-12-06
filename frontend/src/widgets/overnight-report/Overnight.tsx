import { useQuery } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { useSource } from "@/api/useSource";
import { useJobs } from "@/agents/jobs";
import { launchesQuery } from "@/agents/jobs/api";
import { useLoops } from "@/loops/api";
import { StatusPill } from "@/ui";
import { useCardSettings } from "../card";
import { useNow } from "../clock";
import { Private } from "../privacy";
import type { WidgetProps } from "../types";
import {
  clockText,
  costText,
  groupRows,
  headlineOf,
  headlineText,
  jobTitles,
  launchRows,
  nowRows,
  testRows,
  waitingText,
  type NightGroup,
  type NightRow,
  type RowTarget,
} from "./groups";
import {
  hourOf,
  jobSentence,
  launchSentence,
  loopSentence,
  overnightSettingsSchema,
  sinceLabel,
  sinceMs,
  tallyLaunches,
  tallyLoops,
  tallyTests,
  testSentence,
  waitingSentence,
} from "./night";
import { useOpeners } from "./openPage";
import styles from "./Overnight.module.css";

/*
 * C8: the overnight report. Since an hour of yesterday (the card's setting, 18:00 by default): the launches and saved
 * jobs that ran and how they went, the loops as they are now, the test suites run since then, and what waits on you.
 *
 * wi-h2: a headline of counts on top, then the runs grouped by how they went (Failed, Waiting on you, Running, Done: an
 * empty group is not shown), each group a fold (Failed and Waiting on you open, the others closed) of one-line rows with
 * the time, a fixed name and a status pill. Last, the C8 sentences, unchanged, in an "In words" fold (closed). Every row and line opens the page it is
 * about where the app lets a card do that.
 */

const LAUNCHES_INTERVAL_MS = 30_000;

function Line({ text, open, label }: { text: string; open: (() => void) | null; label: string }) {
  return (
    <li className={styles["item"]}>
      {open === null ? (
        <span className={styles["text"]}>{text}</span>
      ) : (
        <button type="button" className={styles["link"]} onClick={open} title={label}>
          {text}
        </button>
      )}
    </li>
  );
}

interface Target {
  open: (() => void) | null;
  label: string;
}

function Row({ row, target }: { row: NightRow; target: Target }) {
  return (
    <li className={styles["row"]}>
      <span className={`mono ${styles["time"] ?? ""}`}>{clockText(row.at)}</span>
      {target.open === null ? (
        <span className={styles["name"]}>{row.name}</span>
      ) : (
        <button type="button" className={styles["rowLink"]} onClick={target.open} title={target.label}>
          {row.name}
        </button>
      )}
      <StatusPill tone={row.tone} className={styles["pill"]}>
        {row.status}
      </StatusPill>
    </li>
  );
}

/** Scrolls the nearest scrolling ancestor (the card's body) just enough to show `el`; never the page itself. */
export function revealInScroller(el: HTMLElement): void {
  for (let box = el.parentElement; box !== null && box !== document.body; box = box.parentElement) {
    const overflow = getComputedStyle(box).overflowY;
    if ((overflow !== "auto" && overflow !== "scroll") || box.scrollHeight <= box.clientHeight) continue;
    const outer = box.getBoundingClientRect();
    const inner = el.getBoundingClientRect();
    if (inner.bottom > outer.bottom)
      box.scrollTop += Math.min(inner.bottom - outer.bottom, inner.top - outer.top);
    else if (inner.top < outer.top) box.scrollTop -= outer.top - inner.top;
    return;
  }
}

interface FoldProps {
  title: string;
  count?: string;
  tone?: NightGroup["tone"];
  initiallyOpen: boolean;
  group?: string;
  children: (id: string, open: boolean) => ReactNode;
}

/** A fold: a button with aria-expanded and aria-controls over a part it shows or hides. A fold the user opens is
 * scrolled into the card's view (the card body only: never the page). */
function Fold({ title, count, tone, initiallyOpen, group, children }: FoldProps) {
  const [open, setOpen] = useState(initiallyOpen);
  const id = useId();
  const section = useRef<HTMLElement>(null);
  const opened = useRef(false);
  useEffect(() => {
    if (open && opened.current && section.current !== null) revealInScroller(section.current);
  }, [open]);
  return (
    <section ref={section} className={styles["group"]} data-group={group}>
      <button
        type="button"
        className={styles["fold"]}
        aria-expanded={open}
        aria-controls={id}
        onClick={() => {
          opened.current = true;
          setOpen((o) => !o);
        }}
      >
        <svg aria-hidden="true" viewBox="0 0 16 16" width="12" height="12" className={styles["chevron"]}>
          <path d="M6 4l4 4-4 4" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
        </svg>
        {tone !== undefined && <span className={styles["dot"]} data-tone={tone} aria-hidden="true" />}
        <span className={styles["groupTitle"]}>{title}</span>
        {count !== undefined && (
          <>
            {" "}
            {/* the name reads "Failed 3" */}
            <span className={`mono ${styles["count"] ?? ""}`}>{count}</span>
          </>
        )}
      </button>
      {children(id, open)}
    </section>
  );
}

/** The groups that start open: what needs you first (Failed and Waiting on you); the rest are folded. */
export const OPEN_AT_START: ReadonlySet<NightGroup["id"]> = new Set(["failed", "waiting"]);

function Group({ group, targets }: { group: NightGroup; targets: Record<RowTarget, Target> }) {
  const count = group.rows.reduce((sum, r) => sum + r.count, 0).toLocaleString("en-US");
  return (
    <Fold
      title={group.title}
      count={count}
      tone={group.tone}
      group={group.id}
      initiallyOpen={OPEN_AT_START.has(group.id)}
    >
      {(id, open) => (
        <ul id={id} className={styles["rows"]} aria-label={group.title} hidden={!open}>
          {group.rows.map((row) => (
            <Row key={row.key} row={row} target={targets[row.target]} />
          ))}
        </ul>
      )}
    </Fold>
  );
}
export function OvernightBody({ source, privacy }: WidgetProps<"agents-attention">) {
  const now = useNow();
  const settings = useCardSettings("overnight-report", overnightSettingsSchema);
  const hour = hourOf(settings.value);
  const since = sinceMs(now, hour);
  const launches = useQuery({
    ...launchesQuery(privacy),
    refetchInterval: LAUNCHES_INTERVAL_MS,
    retry: false,
  });
  const loops = useLoops(privacy);
  const tests = useSource("test-health");
  // saved jobs' titles (the committed templates' fixed labels, shown at every level as on the pad); none until read
  const jobs = useJobs(launches.data?.settings.repos.map((r) => r.id) ?? [], privacy);
  const open = useOpeners();
  const agentsLabel =
    open.agents === null ? "" : open.agentsIsPage ? "Opens the Agents page" : "Opens the Agents grid layout";
  const testsLabel = open.tests === null ? "" : "Opens the layout with the Build and test health card";

  const night = launches.data === undefined ? null : tallyLaunches(launches.data, since);
  const loopTally = loops.data === undefined ? null : tallyLoops(loops.data.loops);
  const testData = tests.status === "ok" && tests.data !== null ? tests.data : null;
  const unavailable = (what: string) => `${what}: not available right now.`;
  const reading = (what: string) => `${what}: reading…`;

  const rows: NightRow[] = [
    ...(launches.data === undefined ? [] : launchRows(launches.data, since, jobTitles(jobs.jobs))),
    ...(testData === null ? [] : testRows(testData, since)),
    ...nowRows(source.data.count, loopTally),
  ];
  const groups = groupRows(rows);
  const headline = headlineOf(rows, launches.data?.launches ?? [], since);
  const targets: Record<RowTarget, Target> = {
    agents: { open: open.agents, label: agentsLabel },
    tests: { open: open.tests, label: testsLabel },
  };

  return (
    <div className={styles["body"]}>
      <p className={styles["since"]}>Since {sinceLabel(now, since)}</p>
      <p className={styles["headline"]}>
        {launches.data === undefined ? (
          launches.isError ? (
            "Runs: not available right now."
          ) : (
            "Reading the runs…"
          )
        ) : (
          <>
            {headlineText(headline)}
            {headline.costUsd !== null && (
              <>
                {" · "}
                <span className="mono">
                  <Private level="amounts">{costText(headline.costUsd)}</Private>
                </span>
              </>
            )}
            {waitingText(headline) !== "" && (
              <span className={styles["waiting"]}>
                {" — "}
                {waitingText(headline)}
              </span>
            )}
          </>
        )}
      </p>
      {groups.length > 0 && (
        <div className={styles["groups"]}>
          {groups.map((group) => (
            <Group key={group.id} group={group} targets={targets} />
          ))}
        </div>
      )}
      <Fold title="In words" initiallyOpen={false} group="words">
        {(id, shown) => (
          <ul id={id} className={styles["list"]} aria-label="Overnight report" hidden={!shown}>
            <Line
              text={
                night !== null
                  ? launchSentence(night.launches)
                  : launches.isError
                    ? unavailable("Launches")
                    : reading("Launches")
              }
              open={open.agents}
              label={agentsLabel}
            />
            <Line
              text={
                night !== null
                  ? jobSentence(night.jobs)
                  : launches.isError
                    ? unavailable("Saved jobs")
                    : reading("Saved jobs")
              }
              open={open.agents}
              label={agentsLabel}
            />
            <Line
              text={
                loopTally !== null
                  ? loopSentence(loopTally)
                  : loops.isError
                    ? unavailable("Loops")
                    : reading("Loops")
              }
              open={open.agents}
              label={agentsLabel}
            />
            <Line
              text={
                testData !== null
                  ? testSentence(tallyTests(testData, since))
                  : tests.status === "unavailable"
                    ? unavailable("Test runs")
                    : reading("Test runs")
              }
              open={open.tests}
              label={testsLabel}
            />
            {/* wi-m (second review R-M-1): a "late" answer holds what needs you back: "reading…", not "Nothing waits" */}
            <Line
              text={source.warmup === "late" ? reading("Waiting on you") : waitingSentence(source.data.count)}
              open={open.agents}
              label={agentsLabel}
            />
          </ul>
        )}
      </Fold>
    </div>
  );
}
