import { memo, useId, useMemo, useState } from "react";
import { useFoldState } from "@/agents/Fold";
import { launchProblem } from "@/agents/LaunchDialog";
import agentStyles from "@/agents/agents.module.css";
import { clockTime } from "@/lib/format";
import { useSettings } from "@/settings";
import { Button, Card } from "@/ui";
import { useNow } from "@/widgets/clock";
import type { PrivacyLevel } from "@/widgets/privacy";
import { useTimeline, type Timeline } from "./api";
import {
  budgetOf,
  buildTimeline,
  DAYS_AT_FIRST,
  eventText,
  FOLDED_KINDS,
  glanceText,
  hiddenText,
  loopLine,
  moneyText,
  perApprovedText,
  waitText,
  type Day,
  type LoopSummary,
  type TimelineEvent,
  type TimelineView as View,
} from "./model";
import styles from "./timeline.module.css";

/*
 * Stage 5.2 U3 (plan §10): the timeline and the cost meter, a card on the Agents page after Loops. Three levels (§3's UI
 * rule): GLANCE, the closed card's one line ("This month: 2 approved, $14.20 spent"); SUMMARY, the card
 * open: the meter (the bar against the monthly budget, cost per approved improvement, the wait median), one line per
 * loop and the per-day list with each loop folded to its active line (go-lives, reverts, stops; the rest counted in one
 * line); DETAIL, a loop opened with "All events": each of its events in the days. Numbers, hashes and fixed labels only;
 * loop names follow the privacy table (model.loopName). Closed by default: it is a look-back, not something to act on.
 */

/** Where the card's open state is remembered (the Agents page cards' key; the id is a stable word). */
export const TIMELINE_CARDS_KEY = "mc.agents.cards.v1";
export const TIMELINE_CARD_ID = "agents-card-timeline";
export const STALE_TEXT = "Could not refresh: showing the timeline as last read.";
/** The collector serves no wait median yet (a question for the planner): the line says so. */
export const WAIT_MEDIAN_S: number | null = null;

export function TimelineSection() {
  const privacy = useSettings((s) => s.privacy);
  const [open, toggle] = useFoldState(TIMELINE_CARDS_KEY, "timeline", false, false);
  const timeline = useTimeline(privacy);
  const bodyId = useId();
  const data = timeline.data;
  // the shared 1 s clock, rounded to the minute: the view is worked out again once a minute or on a new answer
  const minute = Math.floor(useNow() / 60_000) * 60_000;
  const view = useMemo(
    () => (data === undefined ? null : buildTimeline(data, privacy, minute)),
    [data, privacy, minute],
  );
  const glance = view === null ? null : glanceText(view.month, budgetOf(view.month.spendUsd));
  const failed =
    timeline.isError && data === undefined
      ? launchProblem(timeline.error, "The timeline could not be read.")
      : null;
  return (
    <div className={agentStyles["pageCard"]} data-page-card="timeline" data-open={open || undefined}>
      <h2 id={TIMELINE_CARD_ID} tabIndex={-1} className={agentStyles["pageCardHead"]}>
        <button
          type="button"
          className={agentStyles["pageCardToggle"]}
          aria-expanded={open}
          aria-controls={open ? bodyId : undefined}
          onClick={toggle}
        >
          <span aria-hidden="true" className={agentStyles["foldMark"]}>
            {open ? "▾" : "▸"}
          </span>
          Timeline
        </button>
      </h2>
      {open ? (
        <div id={bodyId} className={agentStyles["section"]}>
          <Card header={{ title: "Timeline" }}>
            <TimelineBody
              data={data}
              privacy={privacy}
              loading={timeline.isPending}
              failed={failed}
              stale={timeline.isError && data !== undefined}
              nowMs={minute}
            />
          </Card>
        </div>
      ) : (
        <Card as="div" className={agentStyles["closedCard"] ?? ""}>
          <p className={styles["closedGlance"]} data-timeline-glance="">
            {glance ??
              (failed !== null ? "The timeline could not be read." : <span aria-hidden="true">&nbsp;</span>)}
          </p>
        </Card>
      )}
    </div>
  );
}

/** The card's content (the data container passes the answer; tests render it directly with a fixed "now"). Memoised:
 * the shared clock re-renders the card every second, and the props change only once a minute or on a new answer. */
export const TimelineBody = memo(function TimelineBody({
  data,
  privacy,
  loading = false,
  failed = null,
  stale = false,
  nowMs,
  waitMedianS = WAIT_MEDIAN_S,
}: {
  data: Timeline | undefined;
  privacy: PrivacyLevel;
  loading?: boolean;
  failed?: string | null;
  stale?: boolean;
  /** epoch ms: which month is "this month", and which day is today */
  nowMs: number;
  waitMedianS?: number | null;
}) {
  if (failed !== null)
    return (
      <p role="alert" className={styles["problem"]}>
        {failed}
      </p>
    );
  if (data === undefined) return <p className={styles["muted"]}>{loading ? "Reading the timeline…" : ""}</p>;
  const view = buildTimeline(data, privacy, nowMs);
  return (
    <div className={styles["stack"]}>
      {stale && (
        <p role="status" className={styles["muted"]} data-timeline-stale="">
          {STALE_TEXT}
        </p>
      )}
      <Meter view={view} waitMedianS={waitMedianS} />
      {view.loops.length === 0 ? (
        <p className={styles["muted"]}>No loop has a history yet.</p>
      ) : (
        <Loops view={view} nowMs={nowMs} />
      )}
    </div>
  );
});

function Meter({ view, waitMedianS }: { view: View; waitMedianS: number | null }) {
  const budget = budgetOf(view.month.spendUsd);
  const labelId = useId();
  return (
    <section className={styles["meter"]} aria-labelledby={labelId} data-budget={budget.level}>
      <h3 id={labelId} className={styles["subhead"]}>
        Spend this month
      </h3>
      <div
        className={styles["bar"]}
        role="meter"
        aria-labelledby={labelId}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.min(100, budget.percent)}
        aria-valuetext={budget.text}
      >
        <div className={styles["fill"]} style={{ width: `${String(budget.fill * 100)}%` }} />
        <div className={styles["warnMark"]} aria-hidden="true" />
      </div>
      <p className={styles["budgetLine"]} data-budget-line="">
        {budget.text}
      </p>
      <p className={styles["muted"]} data-per-approved="">
        {perApprovedText(view.month)}
      </p>
      <p className={styles["muted"]} data-wait="">
        {waitText(waitMedianS)}
      </p>
    </section>
  );
}

function Loops({ view, nowMs }: { view: View; nowMs: number }) {
  const [opened, setOpened] = useState<ReadonlySet<string>>(new Set());
  const [shownDays, setShownDays] = useState(DAYS_AT_FIRST);
  const flip = (repo: string) => {
    setOpened((was) => {
      const next = new Set(was);
      if (next.has(repo)) next.delete(repo);
      else next.add(repo);
      return next;
    });
  };
  const names = new Map(view.loops.map((l) => [l.repo, l.short])); // the per-day lines use the short label
  const days = view.days.slice(0, shownDays);
  const older = view.days.length - days.length;
  return (
    <>
      <section aria-label="Spend per loop">
        <h3 className={styles["subhead"]}>Per loop, all time</h3>
        <ul className={styles["loops"]} aria-label="Loops on the timeline">
          {view.loops.map((loop) => (
            <LoopItem
              key={loop.repo}
              loop={loop}
              open={opened.has(loop.repo)}
              onFlip={() => {
                flip(loop.repo);
              }}
            />
          ))}
        </ul>
      </section>
      <section aria-label="Per day">
        <h3 className={styles["subhead"]}>Per day</h3>
        <ol className={styles["days"]} aria-label="Days">
          {days.map((day) => (
            <DayItem key={day.key} day={day} loops={view.loops} opened={opened} names={names} nowMs={nowMs} />
          ))}
        </ol>
        {older > 0 && (
          <Button
            onClick={() => {
              setShownDays((n) => n + DAYS_AT_FIRST);
            }}
          >
            Show older days ({older})
          </Button>
        )}
        {view.undated.length > 0 && <Undated events={view.undated} names={names} />}
      </section>
    </>
  );
}

function LoopItem({ loop, open, onFlip }: { loop: LoopSummary; open: boolean; onFlip: () => void }) {
  const nameId = useId();
  const notes = [
    loop.readable ? null : "its history could not be read",
    loop.historyIncomplete ? "history incomplete" : null,
    loop.versionsTruncated > 0 ? `${String(loop.versionsTruncated)} older versions not shown` : null,
  ].filter((n): n is string => n !== null);
  return (
    <li className={styles["loop"]} data-loop={loop.repo}>
      <div className={styles["loopText"]}>
        <span id={nameId}>
          <span className={styles["loopName"]}>{loop.short}</span>
          {loop.name !== loop.short && <span className={styles["muted"]}> · {loop.name}</span>}
        </span>
        <span className={styles["muted"]} data-loop-line="">
          {loopLine(loop)}
          {notes.length > 0 && ` · ${notes.join(" · ")}`}
        </span>
      </div>
      {loop.events > 0 && (
        <Button aria-expanded={open} aria-describedby={nameId} onClick={onFlip}>
          {open ? "Fewer events" : `All events (${String(loop.events)})`}
        </Button>
      )}
    </li>
  );
}

function dayLabel(day: Day, nowMs: number): string {
  const today = new Date(nowMs);
  const start = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
  if (day.start === start) return "Today";
  const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1).getTime();
  if (day.start === yesterday) return "Yesterday";
  const d = new Date(day.start);
  const year = d.getFullYear() === today.getFullYear() ? "" : ` ${String(d.getFullYear())}`;
  return `${WEEKDAYS[d.getDay()] ?? ""} ${String(d.getDate())} ${MONTHS[d.getMonth()] ?? ""}${year}`;
}

const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

function DayItem({
  day,
  loops,
  opened,
  names,
  nowMs,
}: {
  day: Day;
  loops: readonly LoopSummary[];
  opened: ReadonlySet<string>;
  names: ReadonlyMap<string, string>;
  nowMs: number;
}) {
  const lines: { key: string; event?: TimelineEvent; repo: string; hidden?: TimelineEvent[] }[] = [];
  for (const loop of loops) {
    const own = day.events.filter((e) => e.repo === loop.repo);
    if (own.length === 0) continue;
    if (opened.has(loop.repo)) {
      own.forEach((e, i) => lines.push({ key: `${loop.repo}:${String(i)}`, event: e, repo: loop.repo }));
      continue;
    }
    own
      .filter((e) => FOLDED_KINDS.has(e.kind))
      .forEach((e, i) => lines.push({ key: `${loop.repo}:${String(i)}`, event: e, repo: loop.repo }));
    const hidden = own.filter((e) => !FOLDED_KINDS.has(e.kind));
    if (hidden.length > 0) lines.push({ key: `${loop.repo}:hidden`, repo: loop.repo, hidden });
  }
  // newest first across loops; a folded loop's counted line sits at its newest hidden event
  const when = (l: (typeof lines)[number]) =>
    l.event?.at ?? Math.max(...(l.hidden ?? []).map((e) => e.at ?? 0));
  lines.sort((a, b) => when(b) - when(a));
  return (
    <li className={styles["day"]} data-day={day.key}>
      <div className={styles["dayHead"]}>
        <span className={styles["dayName"]}>{dayLabel(day, nowMs)}</span>
        {day.spendUsd !== null && (
          <span className={styles["daySpend"]} data-day-spend="">
            {moneyText(day.spendUsd)}
          </span>
        )}
      </div>
      <ul className={styles["events"]}>
        {lines.map((l) => (
          <li
            key={l.key}
            className={styles["event"]}
            data-event={l.event?.kind ?? "hidden"}
            data-loop={l.repo}
          >
            <span className={styles["time"]}>
              {l.event?.at != null ? clockTime(l.event.at) : l.hidden !== undefined ? clockTime(when(l)) : ""}
            </span>
            <span className={styles["eventText"]}>
              <span className={styles["eventLoop"]}>{names.get(l.repo)}</span>{" "}
              {l.event !== undefined ? eventText(l.event) : hiddenText(l.hidden ?? [])}
            </span>
          </li>
        ))}
      </ul>
    </li>
  );
}

function Undated({
  events,
  names,
}: {
  events: readonly TimelineEvent[];
  names: ReadonlyMap<string, string>;
}) {
  return (
    <details className={styles["undated"]} data-undated="">
      <summary>Not dated: {events.length === 1 ? "1 event" : `${String(events.length)} events`}</summary>
      <ul className={styles["events"]}>
        {events.map((e, i) => (
          <li
            key={`${e.repo}:${String(i)}`}
            className={styles["event"]}
            data-event={e.kind}
            data-loop={e.repo}
          >
            <span className={styles["time"]} />
            <span className={styles["eventText"]}>
              <span className={styles["eventLoop"]}>{names.get(e.repo)}</span> {eventText(e)}
            </span>
          </li>
        ))}
      </ul>
    </details>
  );
}
