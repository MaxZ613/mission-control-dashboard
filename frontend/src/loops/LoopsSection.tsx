import { useEffect, useId, useState } from "react";
import { create } from "zustand";
import { Fold, useFoldState } from "@/agents/Fold";
import { launchProblem } from "@/agents/LaunchDialog";
import { useSettings } from "@/settings";
import { Button, Card } from "@/ui";
import type { PrivacyLevel } from "@/widgets/privacy";
import agentStyles from "@/agents/agents.module.css";
import {
  LOOPS_INTERVAL_MS,
  useLoop,
  useLoopOptions,
  useLoops,
  type Approved,
  type LoopOptions,
  type LoopRow,
  type StartChoice,
} from "./api";
import { LoopPage, StopControl } from "./LoopPage";
import styles from "./loops.module.css";
import { SetupDialog } from "./SetupDialog";
import {
  bestText,
  bestUnseen,
  endText,
  groupTasks,
  latestStartText,
  matchRepo,
  runDateText,
  topScoreText,
  totalsText,
  type LoopTask,
} from "./tasks";
import { loopTitle, moneyText, rowLabels, rowState } from "./words";

/*
 * Stage 5.1 C6: the Agents page's Loops card (one hook-in line in AgentsPage). s5-loops-list: one card per loop task
 * (the runs grouped by loop.json's name and goal): what is on now (with Open and Stop…), the best version so far from
 * the options route's approved version, the totals, "New loop" for that task, and the ended runs in a History fold. A
 * loop opens in place as its own page, with a way back. Folds like the page's other cards and remembers it per viewer.
 * Needs you's "Open loop" opens a loop here.
 */

/**
 * Which loop is open on the Agents page (Needs you's "Open loop" sets it; `n` changes with every request). `last` is
 * the loop shown last (going back puts the focus on its row's Open button); `mounted` counts the Loops cards on screen,
 * so Needs you offers "Open loop" only where it can open something (review M6: the Grid has no Loops card).
 */
interface LoopNav {
  open: string | null;
  n: number;
  last: string | null;
  mounted: number;
  show: (runId: string | null) => void;
  mount: () => () => void;
}

export const useLoopNav = create<LoopNav>()((set) => ({
  open: null,
  n: 0,
  last: null,
  mounted: 0,
  show: (runId) => {
    set((s) => ({ open: runId, n: s.n + 1, last: runId ?? s.last }));
  },
  mount: () => {
    set((s) => ({ mounted: s.mounted + 1 }));
    return () => {
      set((s) => ({ mounted: Math.max(0, s.mounted - 1) }));
    };
  },
}));

export const LOOPS_CARD_ID = "agents-card-loops";
/** AgentsPage's CARDS_KEY (the page cards' remembered open state; a test checks they match, an import would be a cycle). */
export const PAGE_CARDS_KEY = "mc.agents.cards.v1";
/** s5-loops-list: each task card's History fold, remembered per viewer by the task's hashed key. */
export const LOOP_HISTORY_KEY = "mc.loops.history.v1";
/** fix round L4: a task card's New loop when its repo can't start one (the options give it a problem) */
export const BLOCKED_TEXT = "This task's repo can't start a loop now.";
/** C9 E-6: a failed refresh keeps the rows already listed, with this small notice (as the loop page does). */
export const STALE_TEXT = "Could not refresh: showing the loops as last listed.";

export function LoopsSection() {
  const privacy = useSettings((s) => s.privacy);
  const nav = useLoopNav();
  const [cardOpen, toggle] = useFoldState(PAGE_CARDS_KEY, "loops", true, nav.open !== null);
  /** guided setup, open with the repo to start on (null: the dialog's own default) */
  // 5.2 U1: `start` set when the loop page's history asks to start from the live version
  const [setup, setSetup] = useState<{ repo: string | null; start?: StartChoice } | null>(null);
  const loops = useLoops(privacy);
  const options = useLoopOptions(privacy);
  const bodyId = useId();
  const rows = loops.data?.loops ?? [];
  /** 5.3 FX1: the loop state file can't be read, so no loop can start (kept from the last good listing) */
  const stateNote = loops.data?.state_note ?? null;
  const stateNoteId = useId();
  const tasks = groupTasks(rows);
  const waiting = rows.filter((r) => r.pending_version !== null).length;

  const mount = useLoopNav((s) => s.mount);
  useEffect(() => mount(), [mount]);

  // "Open loop" from Needs you: the card opens (forced above) and its page takes the focus (LoopPage focuses its title).
  // Back: the focus returns to the Open button of the loop just left (review L7), else to the card's heading.
  const listed = loops.data !== undefined;
  useEffect(() => {
    if (nav.n === 0 || nav.open !== null) return;
    const row = document.querySelector<HTMLButtonElement>("[data-return-focus] button");
    (row ?? document.getElementById(LOOPS_CARD_ID))?.focus();
  }, [nav.n, nav.open, listed]);

  return (
    <div className={agentStyles["pageCard"]} data-page-card="loops" data-open={cardOpen || undefined}>
      <h2 id={LOOPS_CARD_ID} tabIndex={-1} className={agentStyles["pageCardHead"]}>
        <button
          type="button"
          className={agentStyles["pageCardToggle"]}
          aria-expanded={cardOpen}
          aria-controls={cardOpen ? bodyId : undefined}
          onClick={toggle}
        >
          <span aria-hidden="true" className={agentStyles["foldMark"]}>
            {cardOpen ? "▾" : "▸"}
          </span>
          Loops
          {loops.data !== undefined && (
            <>
              {" "}
              <span className={agentStyles["pageCardCount"]}>{tasks.length}</span>
            </>
          )}
        </button>
      </h2>
      {cardOpen ? (
        <div id={bodyId} className={agentStyles["section"]}>
          <Card
            header={{
              title: "Loops",
              meta: waiting > 0 ? `${String(waiting)} waiting for your OK` : undefined,
            }}
          >
            {nav.open !== null ? (
              <LoopPage
                runId={nav.open}
                privacy={privacy}
                onBack={() => {
                  nav.show(null);
                }}
                onStartFrom={(repo) => {
                  setSetup({ repo, start: "approved" });
                }}
              />
            ) : (
              <div className={styles["stack"]}>
                <div className={styles["headRow"]}>
                  <p className={styles["muted"]}>
                    Self-improvement loops: each tries new versions, scores them against a baseline and asks
                    you before a better one is used.
                  </p>
                  <Button
                    variant="primary"
                    // 5.3 FX1: no loop can start while the state can't be read: the line below says why
                    disabled={stateNote !== null}
                    aria-describedby={stateNote !== null ? stateNoteId : undefined}
                    onClick={() => {
                      setSetup({ repo: null });
                    }}
                  >
                    New loop
                  </Button>
                </div>
                {stateNote !== null && (
                  // 5.3 FX1: said before anyone tries a start (the backend's sentence, verbatim: one home)
                  <p id={stateNoteId} role="status" className={styles["problem"]} data-loops-state-note="">
                    {stateNote}
                  </p>
                )}
                <LoopList
                  rows={rows}
                  stateNoteId={stateNote !== null ? stateNoteId : null}
                  options={options.data}
                  privacy={privacy}
                  returnTo={nav.last}
                  loading={loops.isPending}
                  failed={
                    loops.isError && loops.data === undefined
                      ? launchProblem(loops.error, "The loops could not be listed.")
                      : null
                  }
                  stale={loops.isError && loops.data !== undefined}
                  onOpen={(runId) => {
                    nav.show(runId);
                  }}
                  onNewLoop={(repo) => {
                    setSetup({ repo });
                  }}
                />
              </div>
            )}
          </Card>
        </div>
      ) : (
        <Card as="div" className={agentStyles["closedCard"] ?? ""}>
          <span aria-hidden="true">&nbsp;</span>
        </Card>
      )}
      {setup !== null && (
        <SetupDialog
          privacy={privacy}
          initialRepo={setup.repo}
          initialStart={setup.start ?? null}
          onClose={() => {
            setSetup(null);
          }}
        />
      )}
    </div>
  );
}

export function LoopList({
  rows,
  loading,
  failed,
  onOpen,
  onNewLoop = () => undefined,
  options,
  privacy = "off",
  returnTo = null,
  stale = false,
  stateNoteId = null,
}: {
  rows: readonly LoopRow[];
  loading: boolean;
  failed: string | null;
  /** C9 E-6: the last refresh failed; the rows are the last ones listed */
  stale?: boolean;
  onOpen: (runId: string) => void;
  /** a task card's New loop: guided setup on that task's repo (null: no single repo matched it) */
  onNewLoop?: (repo: string | null) => void;
  /** the options route's answer (the approved versions and the repo ids), once it came */
  options?: LoopOptions | undefined;
  privacy?: PrivacyLevel;
  /** the loop shown last: its line is marked so going back can focus its Open button */
  returnTo?: string | null;
  /** 5.3 FX1: the id of the page's state line while loop state can't be read: every task card's New loop is off and
   * points to it (also a card whose repo matched none of the options) */
  stateNoteId?: string | null;
}) {
  if (failed !== null)
    return (
      <p role="alert" className={styles["problem"]}>
        {failed}
      </p>
    );
  if (loading) return <p className={styles["muted"]}>Listing the loops…</p>;
  const notice = stale && (
    <p role="status" className={styles["muted"]} data-loops-stale="">
      {STALE_TEXT}
    </p>
  );
  if (rows.length === 0)
    return (
      <>
        {notice}
        <p className={styles["empty"]}>No loops yet. Start one with New loop.</p>
      </>
    );
  return (
    <>
      {notice}
      <ul className={styles["tasks"]} aria-label="Loops">
        {groupTasks(rows).map((task) => (
          <TaskCard
            key={task.key}
            task={task}
            options={options}
            privacy={privacy}
            returnTo={returnTo}
            onOpen={onOpen}
            onNewLoop={onNewLoop}
            stateNoteId={stateNoteId}
          />
        ))}
      </ul>
    </>
  );
}

function TaskCard({
  task,
  options,
  privacy,
  returnTo,
  onOpen,
  onNewLoop,
  stateNoteId,
}: {
  task: LoopTask;
  options: LoopOptions | undefined;
  privacy: PrivacyLevel;
  returnTo: string | null;
  onOpen: (runId: string) => void;
  onNewLoop: (repo: string | null) => void;
  stateNoteId: string | null;
}) {
  const goalId = useId();
  const blockedId = useId();
  const newest = task.runs[0];
  const stopped = newest === undefined || newest.status === "stopped";
  // one detail request per card, for its newest run: at the list's pace while it runs, never once it stopped (and
  // then kept: an ended run never changes by itself)
  const detail = useLoop(newest?.run_id ?? null, privacy, stopped ? false : LOOPS_INTERVAL_MS, stopped);
  if (newest === undefined) return null;
  const repo = matchRepo(task, options);
  // fix round L4: this task's repo can't start a loop now (one runs there): never another task's repo instead
  const blocked = repo !== null && repo.problem !== null;
  const unseen = rowLabels(newest).unseen;
  const latest = repo === null ? null : latestStartText(detail.data, repo.approved, unseen);
  return (
    <li className={styles["task"]} data-task={task.key}>
      <div className={styles["taskHead"]}>
        <h3 id={goalId} className={styles["taskTitle"]}>
          {loopTitle(task)}
        </h3>
        <div className={styles["taskNew"]}>
          <Button
            aria-describedby={[goalId, blocked ? blockedId : null, stateNoteId]
              .filter((id) => id !== null)
              .join(" ")}
            disabled={blocked || stateNoteId !== null}
            onClick={() => {
              onNewLoop(repo?.id ?? null);
            }}
          >
            New loop
          </Button>
          {blocked && (
            <span id={blockedId} className={styles["rowMeta"]}>
              {BLOCKED_TEXT}
            </span>
          )}
        </div>
      </div>
      <dl className={styles["facts"]}>
        <dt>Now</dt>
        <dd data-task-now="">
          {task.now.length === 0 ? (
            <span className={styles["muted"]}>Idle</span>
          ) : (
            <div className={styles["nowRuns"]}>
              {task.now.map((row) => (
                <NowRun
                  key={row.run_id}
                  row={row}
                  goalId={goalId}
                  returnHere={row.run_id === returnTo}
                  onOpen={onOpen}
                />
              ))}
            </div>
          )}
        </dd>
        {repo !== null && (
          <>
            <dt>Approved version</dt>
            <dd data-task-best="">
              <span>{bestText(repo.approved, unseen)}</span>
              {latest !== null && (
                <span className={styles["rowMeta"]} data-latest-start="">
                  {latest}
                </span>
              )}
            </dd>
          </>
        )}
        <dt>Totals</dt>
        <dd data-task-totals="" className={styles["rowMeta"]}>
          {totalsText(task)}
        </dd>
      </dl>
      {task.ended.length > 0 && (
        <Fold
          id={task.key}
          storeKey={LOOP_HISTORY_KEY}
          title={`History (${String(task.ended.length)})`}
          defaultOpen={false}
          level={4}
          as="div"
          describedBy={goalId}
        >
          <ol className={styles["history"]} aria-label="Ended runs, newest first">
            {task.ended.map((row) => (
              <HistoryLine
                key={row.run_id}
                row={row}
                approved={repo?.approved}
                privacy={privacy}
                goalId={goalId}
                returnHere={row.run_id === returnTo}
                onOpen={onOpen}
              />
            ))}
          </ol>
        </Fold>
      )}
    </li>
  );
}

/** One run on a card's Now line: its state, spend of cap, Open and Stop…, each button described by the goal and the
 * run's own state line (fix round M3: a card can have several). */
function NowRun({
  row,
  goalId,
  returnHere,
  onOpen,
}: {
  row: LoopRow;
  goalId: string;
  returnHere: boolean;
  onOpen: (runId: string) => void;
}) {
  const stateId = useId();
  const describedBy = `${goalId} ${stateId}`;
  return (
    <div className={styles["nowRun"]} data-return-focus={returnHere ? "" : undefined}>
      <div className={styles["nowText"]}>
        <span id={stateId} data-loop-state="">
          {rowState(row)}
        </span>
        <span className={styles["rowMeta"]}>
          {`${moneyText(row.spent_usd)} spent of ${moneyText(row.cost_cap_usd)}`}
        </span>
      </div>
      <div className={styles["actions"]}>
        <Button
          aria-describedby={describedBy}
          onClick={() => {
            onOpen(row.run_id);
          }}
        >
          Open
        </Button>
        <StopControl detail={row} describedBy={describedBy} />
      </div>
    </div>
  );
}

/** One ended run: its date, why it stopped, its top unseen score, spend of cap and Open. Its detail (the date and
 * the score) is read once, only while the History fold is open (the fold mounts its lines), and never polled. */
function HistoryLine({
  row,
  approved,
  privacy,
  goalId,
  returnHere,
  onOpen,
}: {
  row: LoopRow;
  /** the task's approved version (undefined: no single options repo matched the task, so it is not known) */
  approved: Approved | undefined;
  privacy: PrivacyLevel;
  goalId: string;
  returnHere: boolean;
  onOpen: (runId: string) => void;
}) {
  const lineId = useId();
  const detail = useLoop(row.run_id, privacy, false, true).data;
  const date = runDateText({ started_at: row.started_at ?? detail?.started_at, feed: detail?.feed });
  const best = detail === undefined ? null : bestUnseen(detail);
  const parts = [
    ...(date === null ? [] : [date]),
    endText(row),
    ...(best === null ? [] : [topScoreText(best, approved, rowLabels(row).unseen)]),
    `${moneyText(row.spent_usd)} of ${moneyText(row.cost_cap_usd)}`,
  ];
  return (
    <li className={styles["historyLine"]} data-return-focus={returnHere ? "" : undefined}>
      <span id={lineId}>{parts.join(" · ")}</span>
      <Button
        className={styles["openButton"] ?? ""}
        aria-describedby={`${goalId} ${lineId}`}
        onClick={() => {
          onOpen(row.run_id);
        }}
      >
        Open
      </Button>
    </li>
  );
}
