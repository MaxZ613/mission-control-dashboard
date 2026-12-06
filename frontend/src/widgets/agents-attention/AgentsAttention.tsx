import { useQueryClient } from "@tanstack/react-query";
import { useId, useState, type ReactNode } from "react";
import { LaunchRequestList, useOpenRequests } from "@/agents/LaunchRequests";
import { OpenSessionButton } from "@/agents/OpenSessionButton";
import type { NamedSession } from "@/agents/session";
import { AGENTS_KEYS, changeAgentsSettings, type StuckItem, type YourTurnItem } from "@/api/agents";
import { ApiError } from "@/api/client";
import { Button } from "@/ui";
import { useNow } from "../clock";
import type { WidgetProps } from "../types";
import styles from "../agents-status/Agents.module.css";
import { AgentIcon, AgentPill, CollectorNote, duration, REASONS, secondsNow } from "../agents-status/common";
import { modelLine, RunNames } from "../agents-status/naming";
import { useAlertHighlight } from "@/alerts/highlight";
import { SnoozeButton, SnoozedFold } from "@/alerts/QuietControls";
import { NeedsYouLoops, useWaitingLoops } from "@/loops/NeedsYouLoops";
import { usePrivacy } from "../privacy";
import own from "./Attention.module.css";

/** The note after a click on a notification whose run(s) no longer need the user. */
export const GONE_TEXT = "That agent is no longer waiting.";

/** The empty card's one line (A3c). */
export const ALL_CLEAR_TEXT = "All clear: nothing needs you";

/** B4: the section headings. */
export const SECTIONS = {
  needs: "Needs you",
  turn: "Your turn",
  stuck: "May be stuck",
  requests: "Launch requests", // B8c: what an agent asked to launch (each still needs the user's Hello)
} as const;

/** B8c: a card narrower than this shows the compact request list (no note line). */
export const REQUESTS_COMPACT_BELOW_W = 8;

/** B4: a stuck rule in plain words (the server's numbers only; a tool is named only when it is a built-in one). */
export function stuckText(item: StuckItem, seconds: number): string {
  if (item.rule === "no_activity")
    return `No activity for ${String(Math.max(1, Math.floor(seconds / 60)))} min`;
  if (item.rule === "tool_failures")
    return `${item.tool ?? "A tool"} failed ${String(item.count)} times in a row`;
  return `${String(item.count)} API retries in a row`;
}

/** 5.2 BW: below this age the held-back work's end is "just now". */
export const JUST_NOW_S = 60;

/** 5.2 BW: when the background work that held a Your turn row back ended, after its finish time: "tests ended just
 * now", "background work ended 3m ago"; "" when nothing held it back. `seconds` is the row's age now (since its turn
 * end); the work's age is that minus the gap between the two server times, so no client clock is compared with a
 * server one. */
export function workEndedText(item: YourTurnItem, seconds: number): string {
  if (item.work_ended_at === null || item.ended_at === null) return "";
  const gap = (Date.parse(item.work_ended_at) - Date.parse(item.ended_at)) / 1000;
  if (Number.isNaN(gap)) return "";
  const age = Math.max(0, seconds - gap);
  const what = item.work_label === "tests" ? "tests" : "background work";
  return `${what} ended ${age < JUST_NOW_S ? "just now" : `${duration(age)} ago`}`;
}

/** 5.3 E2b item 5: the tooltip of Seen on a failed row (it clears the row until the run fails again). */
export const FAILED_SEEN_TITLE = "Clear it from Needs you; it comes back only if this run fails again";

/** B4: why a Seen click did not stick, as one fixed sentence. */
export function seenProblem(error: unknown): string {
  if (error instanceof ApiError && error.error === "collector down")
    return "The collector is not running, so it was not marked seen.";
  return "It could not be marked seen.";
}

function rowClass(lit: boolean, ...extra: (string | undefined)[]): string {
  return [styles["run"], styles["attention"], ...extra, lit ? styles["highlight"] : undefined]
    .filter(Boolean)
    .join(" ");
}

/** B4 defaults: the header's count, the server's `count` (what needs the user plus what may be stuck, as the sidebar
 * badge counts; a finished "your turn" row is listed but not counted). */
export function countText(count: number): string {
  return `${String(count)} ${count === 1 ? "needs" : "need"} you`;
}

/** The card's header (b9b F8): the server's count plus the open launch requests, as the sidebar badge and the Agents
 * page's Needs you count them; nothing when both are none (the body's one line says "All clear"). */
export function NeedsCount({ count }: { count: number }) {
  const total = count + useOpenRequests().requests.length;
  return total === 0 ? null : <>{countText(total)}</>;
}

function Heading({ text }: { text: string }) {
  return <h3 className={own["heading"]}>{text}</h3>;
}

/** B5 follow-up: a B4 row's "open-session" action (null without one: a CLI session, privacy full). */
function openSessionId(item: YourTurnItem | StuckItem): string | null {
  const action = item.actions.find((a) => a.id === "open-session");
  return action?.id === "open-session" ? action.desktop_id : null;
}

/** B5 follow-up: a row's controls, ending with B5's compact "Open in Claude" (no button without a desktop id). The
 * cell is always there, so every row of the card ends in the same column whether or not it has a button. */
function RowControls({
  desktopId,
  session,
  onOpened,
  children,
}: {
  desktopId: string | null;
  session: NamedSession;
  onOpened?: (() => void) | undefined;
  children?: ReactNode;
}) {
  return (
    <span className={styles["actions"]}>
      {children}
      <OpenSessionButton desktopId={desktopId} session={session} compact onOpened={onOpened} />
    </span>
  );
}

/**
 * Needs you (approval, input, failed: oldest first), May be stuck (longest first) and Your turn (finished, newest
 * first, with Seen): the server's order and its lists; a run is in one of them only. Plain blocks with an h3 each, not
 * landmarks (a panel is the region; its lists are named). Every row ends with B5's Open in Claude: a Needs you row
 * from its desktop id, a B4 row from its "open-session" action (its "mark-seen" action is Seen). On a Your turn row a
 * successful open also marks it seen; on the other rows opening marks nothing (they clear on their own).
 */
export function AgentsAttentionBody({ source, size }: WidgetProps<"agents-attention">) {
  const now = useNow();
  const asks = useOpenRequests(); // B8c (second review M2): the Launch requests group, on the Grid and the Agents page
  const loopPrivacy = usePrivacy(); // stage 5.1 C6: promotion cards waiting (src/loops)
  const loopCards = useWaitingLoops(loopPrivacy);
  const client = useQueryClient();
  const { items, your_turn: turns, stuck, snoozed } = source.data;
  const highlighted = useAlertHighlight((s) => s.runIds);
  // run@end of rows the user marked seen: hidden at once, until the next answer (which no longer lists them)
  const [marked, setMarked] = useState<ReadonlySet<string>>(new Set());
  const [problem, setProblem] = useState<string | null>(null);
  const rowId = useId();
  const shownTurns = turns.filter((t) => !marked.has(`${t.run_id}@${t.ended_at ?? ""}`));
  // 5.3 E2b item 5: a failed row marked Seen is hidden at once too (the server leaves it out until it fails again)
  const shownItems = items.filter(
    (i) => !(i.reason === "failed" && marked.has(`${i.run_id}@${i.since ?? ""}`)),
  );
  const all = [...shownItems, ...shownTurns, ...stuck];
  const gone = highlighted.length > 0 && !all.some((item) => highlighted.includes(item.run_id));

  const markSeen = async (item: YourTurnItem) => {
    const action = item.actions.find((a) => a.id === "mark-seen");
    if (action?.id !== "mark-seen") return;
    await markSeenAt(action.run_id, `${item.run_id}@${item.ended_at ?? ""}`, action.turn_ended_at);
  };

  /** B4 Seen, and (5.3 E2b item 5) Seen on a failed row: the same mark-seen change (run id, the time it names: the turn
   * end, or the failure's since), so a failed row comes back only when the run fails again. */
  const markSeenAt = async (runId: string, key: string, at: string) => {
    setProblem(null);
    setMarked((m) => new Set(m).add(key));
    try {
      await changeAgentsSettings({ run_id: runId, turn_ended_at: at });
      await client.invalidateQueries({
        predicate: (query) => (AGENTS_KEYS as readonly unknown[]).includes(query.queryKey[0]),
      });
    } catch (error: unknown) {
      setMarked((m) => {
        const next = new Set(m);
        next.delete(key);
        return next;
      });
      setProblem(seenProblem(error));
    }
  };

  return (
    // 5.2 RW: the body is a size container, so a narrow card (a phone, a small grid cell) puts each row on two lines
    <div className={`${styles["body"] ?? ""} ${own["narrowable"] ?? ""}`} data-attention-body="">
      {gone && (
        <p role="status" className={styles["alertNote"]}>
          {GONE_TEXT}
        </p>
      )}
      {all.length === 0 && asks.requests.length === 0 && loopCards.rows.length === 0 && !loopCards.failed ? (
        // A3c: one calm line, centred both ways; the header says nothing then (meta), so "all clear" is said once.
        // wi-m (second review R-M-1): not while "late": the server holds what needs you back until it is caught up,
        // so an empty list is not "all clear" (the Panel's late note above says why)
        source.warmup === "late" ? null : (
          <p className={styles["allClear"]}>{ALL_CLEAR_TEXT}</p>
        )
      ) : (
        <>
          {shownItems.length > 0 && (
            <div className={own["section"]}>
              <Heading text={SECTIONS.needs} />
              <ul className={styles["list"]} aria-label="Needs attention, oldest first">
                {shownItems.map((item) => {
                  const reason = REASONS[item.reason];
                  const lit = highlighted.includes(item.run_id);
                  return (
                    <li
                      key={item.run_id}
                      className={rowClass(lit, own["withOpen"])}
                      data-highlighted={lit || undefined}
                      aria-current={lit ? "true" : undefined}
                    >
                      <AgentIcon kind={item.kind} />
                      <div className={styles["who"]} id={`${rowId}-${item.run_id}`}>
                        <RunNames run={item} second={item.waiting_for ?? modelLine(item)} />
                      </div>
                      {/* 5.2 RW: pill, time and controls as one group (a narrow card puts it under the names) */}
                      <span className={own["facts"]}>
                        {/* the reason is the pill (a narrow card has no room for both); the time stays on small screens */}
                        <AgentPill pill={reason.pill} label={reason.text} />
                        <span className={`mono ${styles["num"] ?? ""} ${styles["keep"] ?? ""}`}>
                          {duration(secondsNow(item.seconds, source.receivedAt, now))}
                        </span>
                        {/* the row's desktop id, as the Running now board uses it (served for desktop kinds below full) */}
                        <RowControls desktopId={item.desktop_id} session={item}>
                          <SnoozeButton runId={item.run_id} describedBy={`${rowId}-${item.run_id}`} />
                          {item.reason === "failed" && item.since !== null && (
                            <Button
                              className={own["seen"] ?? ""}
                              title={FAILED_SEEN_TITLE}
                              aria-describedby={`${rowId}-${item.run_id}`}
                              onClick={() => {
                                const since = item.since ?? "";
                                void markSeenAt(item.run_id, `${item.run_id}@${since}`, since);
                              }}
                            >
                              Seen
                            </Button>
                          )}
                        </RowControls>
                      </span>
                    </li>
                  );
                })}
              </ul>
            </div>
          )}
          {asks.requests.length > 0 && (
            <div className={own["section"]} data-launch-requests="">
              <Heading text={SECTIONS.requests} />
              <LaunchRequestList
                requests={asks.requests}
                presence={asks.presence}
                receivedAt={asks.receivedAt}
                compact={size.w < REQUESTS_COMPACT_BELOW_W}
              />
            </div>
          )}
          <NeedsYouLoops waiting={loopCards} privacy={loopPrivacy} />
          {stuck.length > 0 && (
            <div className={own["section"]}>
              <Heading text={SECTIONS.stuck} />
              <ul className={styles["list"]} aria-label="May be stuck, longest first">
                {stuck.map((item) => {
                  const lit = highlighted.includes(item.run_id);
                  const seconds = secondsNow(item.seconds, source.receivedAt, now);
                  return (
                    <li
                      key={item.run_id}
                      className={rowClass(lit, own["withOpen"])}
                      data-highlighted={lit || undefined}
                      aria-current={lit ? "true" : undefined}
                    >
                      <AgentIcon kind={item.kind} />
                      <div className={styles["who"]} id={`${rowId}-${item.run_id}`}>
                        <RunNames run={item} second={stuckText(item, seconds)} />
                      </div>
                      <span className={own["facts"]}>
                        <AgentPill pill="waiting" label="May be stuck" />
                        <span className={`mono ${styles["num"] ?? ""} ${styles["keep"] ?? ""}`}>
                          {duration(seconds)}
                        </span>
                        <RowControls desktopId={openSessionId(item)} session={item}>
                          <SnoozeButton runId={item.run_id} describedBy={`${rowId}-${item.run_id}`} />
                        </RowControls>
                      </span>
                    </li>
                  );
                })}
              </ul>
            </div>
          )}
          {shownTurns.length > 0 && (
            <div className={own["section"]}>
              <Heading text={SECTIONS.turn} />
              <ul className={styles["list"]} aria-label="Your turn, newest first">
                {shownTurns.map((item) => {
                  const lit = highlighted.includes(item.run_id);
                  const canMark = item.actions.some((a) => a.id === "mark-seen");
                  const seconds = secondsNow(item.seconds, source.receivedAt, now);
                  // no pill (the heading says it): "Finished", when held-back work ended (5.2 BW), the approximate
                  // label, the model, in the second line
                  const detail = [
                    "Finished",
                    workEndedText(item, seconds),
                    item.approximate ? "approximate" : "",
                    modelLine(item),
                  ]
                    .filter((part) => part !== "")
                    .join(" · ");
                  return (
                    <li
                      key={item.run_id}
                      className={rowClass(lit, own["withAction"])}
                      data-highlighted={lit || undefined}
                      aria-current={lit ? "true" : undefined}
                    >
                      <AgentIcon kind={item.kind} />
                      <div className={styles["who"]} id={`${rowId}-${item.run_id}`}>
                        <RunNames run={item} second={detail} />
                      </div>
                      <span className={`mono ${styles["num"] ?? ""} ${styles["keep"] ?? ""}`}>
                        {`${duration(seconds)} ago`}
                      </span>
                      <RowControls
                        desktopId={openSessionId(item)}
                        session={item}
                        // B4 defaults (user, 2026-11-18): opening the session is answering it, so a successful open
                        // marks the row seen by the same path as Seen (Seen stays, to dismiss without opening)
                        onOpened={canMark ? () => void markSeen(item) : undefined}
                      >
                        <SnoozeButton runId={item.run_id} describedBy={`${rowId}-${item.run_id}`} />
                        {canMark && (
                          <Button
                            className={own["seen"] ?? ""}
                            title="Hide it until this session's next turn ends"
                            // fix round L8: each Seen says whose row it is (the names as shown: masked per privacy)
                            aria-describedby={`${rowId}-${item.run_id}`}
                            onClick={() => void markSeen(item)}
                          >
                            Seen
                          </Button>
                        )}
                      </RowControls>
                    </li>
                  );
                })}
              </ul>
            </div>
          )}
          {problem !== null && (
            <p role="alert" className={own["problem"]}>
              {problem}
            </p>
          )}
        </>
      )}
      {/* 5.2 SN: the snoozed rows, with their wake times and Wake now (shown even when the lists are all clear) */}
      <SnoozedFold items={snoozed} />
      <CollectorNote />
    </div>
  );
}
