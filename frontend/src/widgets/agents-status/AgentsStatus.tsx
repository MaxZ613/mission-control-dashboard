import { useId, useMemo, useRef, useState, type ReactNode } from "react";
import type { AgentsLive } from "@/api/agents";
import { useAlertHighlight } from "@/alerts/highlight";
import { useRunSelection } from "@/agents/selection";
import type { WidgetProps } from "../types";
import styles from "./Agents.module.css";
import { CollectorNote } from "./common";
import { focusAfterLastShown, HiddenRuns, RowHideNote, useRowHide } from "./HiddenRuns";
import { RunTree, type TreeScope } from "./RunTree";
import { buildSections, finishedItems, type TreeItem } from "./treeModel";

/** B6b: the live answer's sections (Running now, Recent pipelines, Older), built once per answer. */
export function useSections(live: AgentsLive) {
  return useMemo(() => buildSections(live), [live]);
}

/** A folded list behind one line ("2 older idle", "1 recent pipeline"), collapsed at first. `force` (5.2 SY) holds it
 * open while it is true ("Show in list" or an alert's highlight names a run inside). */
function Fold({
  line,
  force = false,
  children,
}: {
  line: string;
  force?: boolean;
  children: (listId: string) => ReactNode;
}) {
  const [chosen, setOpen] = useState(false);
  const open = chosen || force;
  const listId = useId();
  return (
    <div className={styles["older"]}>
      <button
        type="button"
        className={styles["olderToggle"]}
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        onClick={() => {
          setOpen(!open);
        }}
      >
        {open ? "▾" : "▸"} {line}
      </button>
      {open && children(listId)}
    </div>
  );
}

/** A3b: the runs idle for longer than the server's stale_after_s, behind one line ("2 older idle"), collapsed at first.
 * B6a: the Agents page shows it as a section of its own. B6b: as a tree (an older run's older subagents under it). */
export function OlderIdle({
  items,
  count,
  receivedAt,
  scope,
  folded = true,
}: {
  items: TreeItem[];
  count: number;
  receivedAt: number | null;
  scope: TreeScope;
  /** s4-ui: false on the Agents page, whose Older card folds itself (no fold inside a fold). */
  folded?: boolean;
}) {
  if (count === 0) return null;
  const shown = items.reduce((sum, i) => sum + 1 + countBelow(i), 0);
  const more = count - shown; // the server lists at most 100; the count is exact
  const list = (listId?: string) => (
    <>
      <RunTree
        {...(listId === undefined ? {} : { id: listId })}
        items={items}
        label="Older idle agents"
        scope={scope}
        receivedAt={receivedAt}
      />
      {more > 0 && <p className={styles["sub"]}>and {String(more)} more</p>}
    </>
  );
  if (!folded) return list();
  return <Fold line={`${String(count)} older idle`}>{list}</Fold>;
}

/** 5.2 BG: how many of Running now's idle runs (the counted ones: not stale) have background work open, for the Idle
 * count's "(1 background)". A part of the idle count, never added to it. */
export function backgroundCount(items: TreeItem[]): number {
  return items.reduce(
    (sum, i) =>
      sum +
      (i.run.pill === "idle" && !i.run.stale && i.run.background != null ? 1 : 0) +
      backgroundCount(i.children),
    0,
  );
}

function countBelow(item: TreeItem): number {
  return item.children.reduce((sum, c) => sum + 1 + countBelow(c), 0);
}

/** 5.2 SY: the sessions whose turn ended with the "done" label (their result went to their planner), off Running now,
 * behind one line ("2 finished"), collapsed at first; open while "Show in list" or a highlight names one of them. Each
 * keeps its Done pill, its background work and its helpers' line. Nothing when there is none. */
export function FinishedRuns({
  live,
  receivedAt,
  scope,
}: {
  live: Pick<AgentsLive, "finished" | "finished_total">;
  receivedAt: number | null;
  scope: TreeScope;
}) {
  const items = useMemo(() => finishedItems(live), [live]);
  const selection = useRunSelection();
  const lit = useAlertHighlight((s) => s.runIds);
  const count = Math.max(live.finished_total, items.length);
  if (count === 0) return null;
  const named = (runId: string | null | undefined) => runId != null && items.some((i) => i.id === runId);
  const force = named(selection?.revealed) || lit.some((runId) => named(runId));
  const more = count - items.length; // the server lists at most 100; the count is exact
  return (
    <Fold line={`${String(count)} finished`} force={force}>
      {(listId) => (
        <>
          <RunTree id={listId} items={items} label="Finished agents" scope={scope} receivedAt={receivedAt} />
          {more > 0 && <p className={styles["sub"]}>and {String(more)} more</p>}
        </>
      )}
    </Fold>
  );
}

/** B6b: the pipelines with no step running, behind one line. */
export function RecentPipelines({
  items,
  receivedAt,
  scope,
}: {
  items: TreeItem[];
  receivedAt: number | null;
  scope: TreeScope;
}) {
  if (items.length === 0) return null;
  return (
    <Fold line={`${String(items.length)} recent pipeline${items.length === 1 ? "" : "s"}`}>
      {(listId) => (
        <RunTree id={listId} items={items} label="Recent pipelines" scope={scope} receivedAt={receivedAt} />
      )}
    </Fold>
  );
}

/** The live runs as a tree: each root run with its family under it (subagents, side sessions, forks, resumes), and each
 * pipeline as one group under its implementer. Runs idle for longer than stale_after_s are off it (a stale or ended
 * parent of a live child stays, dimmed) and behind one line. In the grid every family starts closed. */
export function AgentsStatusBody({ source }: WidgetProps<"agents-live">) {
  const { counts } = source.data;
  const selection = useRunSelection();
  const olderApart = selection?.olderApart === true;
  const scope: TreeScope = selection === null ? "grid" : "page";
  const sections = useSections(source.data);
  const background = useMemo(() => backgroundCount(sections.running), [sections.running]);
  const body = useRef<HTMLDivElement>(null);
  const { hidden, hidden_total: hiddenTotal } = source.data;
  const hiddenNow = useMemo(
    () => (hidden.length >= hiddenTotal ? hidden.map((run) => run.run_id) : null),
    [hidden, hiddenTotal],
  );
  const rowHide = useRowHide(hiddenNow);
  return (
    <div className={styles["body"]} ref={body}>
      <dl className={styles["counts"]} aria-label="Live agents by status">
        <div>
          <dt>Working</dt>
          <dd className="mono">{counts.working}</dd>
        </div>
        <div>
          <dt>Waiting for you</dt>
          <dd className="mono">{counts.waiting}</dd>
        </div>
        <div>
          <dt>Idle</dt>
          <dd className="mono">
            {counts.idle}
            {background > 0 && (
              <span className={styles["countNote"]} data-count-background="">
                {" "}
                ({String(background)} background)
              </span>
            )}
          </dd>
        </div>
      </dl>
      {sections.running.length === 0 ? (
        <div className={styles["empty"]}>
          <span>No agents running</span>
        </div>
      ) : (
        <RunTree
          items={sections.running}
          label="Live agents"
          scope={scope}
          receivedAt={source.receivedAt}
          onHide={scope === "page" ? rowHide.hide : undefined} // 5.3 FX1: Agents page only; the grid stays simple
        />
      )}
      <RowHideNote state={rowHide} />
      <RecentPipelines items={sections.recent} receivedAt={source.receivedAt} scope={scope} />
      <FinishedRuns live={source.data} receivedAt={source.receivedAt} scope={scope} />
      {sections.leftOut > 0 && (
        <p className={styles["sub"]}>{String(sections.leftOut)} runs left out of the tree</p>
      )}
      {/* HR: "Hidden (N)" beside "older idle" (on the Agents page, where Older is its own card, it stands alone) */}
      {((!olderApart && counts.older_idle > 0) || source.data.hidden_total > 0) && (
        <div className={styles["footer"]}>
          {!olderApart && (
            <OlderIdle
              items={sections.older}
              count={counts.older_idle}
              receivedAt={source.receivedAt}
              scope={scope}
            />
          )}
          <HiddenRuns
            runs={source.data.hidden}
            total={source.data.hidden_total}
            onLastShown={() => {
              focusAfterLastShown(body.current);
            }}
          />
        </div>
      )}
      <CollectorNote />
    </div>
  );
}
