import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { RUN_ID_RX, WARMUP_LOADING_TEXT, type AgentRun, type AgentsLive } from "@/api/agents";
import { useSource, type Source } from "@/api/useSource";
import { useAlertHighlight } from "@/alerts/highlight";
import { deskRunNow, pendingDeskRun, useDeskOpen } from "@/alerts/desk";
import { FocusControl } from "@/alerts/QuietControls";
import { rememberChoice } from "@/lib/remembered";
import { useSettings } from "@/settings";
import { Header } from "@/shell/Header";
import { Button, Card } from "@/ui";
import { OlderIdle, useSections } from "@/widgets/agents-status/AgentsStatus";
import { Panel, PanelView } from "@/widgets/Panel";
import { PrivacyProvider, type PrivacyLevel } from "@/widgets/privacy";
import { getWidget } from "@/widgets/registry";
import type { WidgetDefinition } from "@/widgets/types";
import styles from "./agents.module.css";
import { useFoldState } from "./Fold";
import { launchedShown, LaunchedSection, useLaunches } from "./launch";
import { RunDetailPanel } from "./RunDetail";
import { LoopsSection } from "@/loops/LoopsSection";
import { TimelineSection } from "@/timeline/TimelineSection";
import {
  DETAIL_PANEL_ID,
  DETAILS_ATTR,
  detailHeading,
  RunSelectionContext,
  type RunSelection,
} from "./selection";

export const PAGE_HINT = "What needs you, what's running, and what each run did";

/* --- s4-ui: the page's cards (Needs you, Running now, Launched, Older): a count, collapsible, remembered per viewer --- */

/** Where the cards' open state is remembered. */
export const CARDS_KEY = "mc.agents.cards.v1";
export type PageCardId = "needs" | "running" | "launched" | "older";
export const CARD_NAMES: Record<PageCardId, string> = {
  needs: "Needs you",
  running: "Running now",
  launched: "Launched",
  older: "Older",
};
/** The jump row's shorter names. */
const JUMP_NAMES: Record<PageCardId, string> = {
  needs: "Needs you",
  running: "Running",
  launched: "Launched",
  older: "Older",
};
const CARD_OPEN: Record<PageCardId, boolean> = { needs: true, running: true, launched: true, older: false };
/** The card's heading (the jump row's target: focusable by script only). */
export const cardTargetId = (id: PageCardId): string => `agents-card-${id}`;

/**
 * A page-only wrapper (Draft 2 H1: never in Panel or Card, so the Grid's widgets are unchanged): a heading holding the
 * toggle (the accordion pattern), laid over the card's own title, which steps aside for it (the card stays named by it).
 * Closed, the card is a one-line strip and its content is unmounted.
 */
function PageCard({
  id,
  count,
  force,
  children,
}: {
  id: PageCardId;
  count: number | null;
  force: boolean;
  children: ReactNode;
}) {
  const [open, toggle] = useFoldState(CARDS_KEY, id, CARD_OPEN[id], force);
  const bodyId = useId();
  return (
    <div className={styles["pageCard"]} data-page-card={id} data-open={open || undefined}>
      <h2 id={cardTargetId(id)} tabIndex={-1} className={styles["pageCardHead"]}>
        <button
          type="button"
          className={styles["pageCardToggle"]}
          aria-expanded={open}
          aria-controls={open ? bodyId : undefined}
          onClick={toggle}
        >
          <span aria-hidden="true" className={styles["foldMark"]}>
            {open ? "▾" : "▸"}
          </span>
          {CARD_NAMES[id]}
          {count !== null && (
            <>
              {" "}
              <span className={styles["pageCardCount"]}>{count}</span>
            </>
          )}
        </button>
      </h2>
      {open ? (
        <div id={bodyId} className={styles["section"]}>
          {children}
        </div>
      ) : (
        <Card as="div" className={styles["closedCard"] ?? ""}>
          <span aria-hidden="true">&nbsp;</span>
        </Card>
      )}
    </div>
  );
}

/** A registered widget shown under a section name of the page's own. */
function section(id: string, title: string): WidgetDefinition | undefined {
  const definition = getWidget(id);
  return definition === undefined ? undefined : { ...definition, title };
}

/** The stale runs (the board leaves them out on this page): the same tree and "and N more" line, in the Older card,
 * which folds itself (s4-ui: no "N older idle" fold inside it). */
function OlderSection({ source }: { source: Source<AgentsLive> }) {
  const privacy = useSettings((s) => s.privacy);
  if (source.warmup === "loading") {
    // wi-m: the server is still reading its store (after a start or a reset): no rows, no "No older runs" yet
    return (
      <Card header={{ title: "Older" }} aria-busy>
        <p className={styles["olderEmpty"]}>{WARMUP_LOADING_TEXT}</p>
      </Card>
    );
  }
  if (source.data === null) return null;
  return <OlderCard live={source.data} receivedAt={source.receivedAt} privacy={privacy} />;
}

function OlderCard({
  live,
  receivedAt,
  privacy,
}: {
  live: AgentsLive;
  receivedAt: number | null;
  privacy: PrivacyLevel;
}) {
  const { counts } = live;
  const { older } = useSections(live);
  return (
    <Card header={{ title: "Older" }}>
      <PrivacyProvider level={privacy}>
        {counts.older_idle === 0 ? (
          <p className={styles["olderEmpty"]}>No older runs.</p>
        ) : (
          <OlderIdle
            items={older}
            count={counts.older_idle}
            receivedAt={receivedAt}
            scope="page"
            folded={false}
          />
        )}
      </PrivacyProvider>
    </Card>
  );
}

const MOVES: Record<string, (index: number, last: number) => number> = {
  ArrowDown: (i, last) => Math.min(i + 1, last),
  ArrowUp: (i) => Math.max(i - 1, 0),
  Home: () => 0,
  End: (_i, last) => last,
};

function runIds(runs: readonly AgentRun[], out: Set<string>): Set<string> {
  for (const run of runs) {
    out.add(run.run_id);
    runIds(run.children, out);
  }
  return out;
}

/** The page's counts and which card holds a run (one pass per answer). */
function usePageFacts(privacy: PrivacyLevel, live: AgentsLive | null) {
  const attention = useSource("agents-attention").data;
  const launches = useLaunches(privacy).data; // the Launched card's own query (same key and interval): no new polling
  return useMemo(() => {
    const needs = new Set<string>();
    if (attention !== null) {
      for (const item of [...attention.items, ...attention.your_turn, ...attention.stuck])
        needs.add(item.run_id);
    }
    const running =
      live === null
        ? new Set<string>()
        : runIds(
            live.groups.flatMap((g) => g.runs),
            new Set(),
          );
    live?.tree?.nodes.forEach((node) => {
      if (!node.stale) running.add(node.run_id);
    });
    // 5.2 SY: a done session is in Running now's Finished fold (its card opens for it; it is never in the count)
    live?.finished.forEach((run) => running.add(run.run_id));
    const older = live === null ? new Set<string>() : runIds(live.older, new Set());
    const launched = new Set((launches?.launches ?? []).map((l) => l.run_id));
    const shown = launchedShown(launches);
    const counts: Record<PageCardId, number | null> = {
      // wi-m (second review R-M-1): a "late" answer serves nothing that needs the user, so no number, not "0"
      needs:
        attention === null || attention.warmup !== "ready"
          ? null
          : attention.count + (launches?.requests.length ?? 0),
      running: live === null ? null : live.counts.working + live.counts.waiting + live.counts.idle,
      launched: shown ? launches.launches.length : null,
      older: live === null ? null : live.counts.older_idle,
    };
    const holds: Record<PageCardId, Set<string>> = { needs, running, launched, older };
    return { counts, holds, launchedShown: shown };
  }, [attention, live, launches]);
}

/**
 * B6a: the Agents page, a view of its own beside the layouts (the shell was kept ready for it). Needs you (the attention
 * widget as it is), Running now (the live board), Launched, Older (the stale runs), and the selected run's detail.
 * s4-ui: each card has a count and folds (remembered per viewer), and a jump row at the top moves to each. The
 * keyboard: B6b's run trees move their own focus (the arrow keys, Home, End; Enter opens a run); outside a tree (the
 * launched runs, the detail's children) the arrow keys move between the Details buttons. Escape closes the detail and
 * puts the focus back on what opened it (or on its run's tree item, or its Details button).
 */
export function AgentsPage({ onOpenGrid }: { onOpenGrid?: (() => void) | undefined }) {
  const privacy = useSettings((s) => s.privacy);
  const [selected, setSelected] = useState<string | null>(pendingDeskRun);
  const [revealing, setRevealing] = useState<{ runId: string; launchId: string | null; n: number } | null>(
    null,
  );
  const trigger = useRef<HTMLElement | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const lists = useRef<HTMLDivElement>(null);
  // 5.2 WU/RW: the live board, held steady through a warm-up by the data hook for every reader (api/steadyLive.ts)
  const live = useSource("agents-live");
  const facts = usePageFacts(privacy, live.data);
  const highlighted = useAlertHighlight((s) => s.runIds);
  const revealed = revealing?.runId ?? null;

  const [moved, setMoved] = useState(0);
  const open = useCallback((runId: string, from: HTMLElement | null) => {
    if (!RUN_ID_RX.test(runId)) return;
    // b9b F7: a child or pipeline step inside the detail is gone once the panel shows its run: the focus goes to the
    // panel's heading, and Escape still goes back to what opened the detail in the first place
    if (from?.closest(`#${DETAIL_PANEL_ID}`) != null) setMoved((n) => n + 1);
    else trigger.current = from;
    setSelected(runId);
    // (review R1) what "Show in list" opened stays open until the next "Show in list": folding it again when another
    // run's detail opens would unmount the button just used (the focus would drop to <body>, Escape could not go back)
  }, []);
  const close = useCallback(() => {
    const runId = selected;
    setSelected(null);
    // back to the button that opened it; if that row is gone, to its run's button anywhere on the page
    const back =
      trigger.current?.isConnected === true
        ? trigger.current
        : runId === null
          ? null
          : (root.current?.querySelector<HTMLElement>(`[role="treeitem"][data-run-item="${runId}"]`) ??
            root.current?.querySelector<HTMLElement>(`[${DETAILS_ATTR}="${runId}"]`) ??
            null);
    back?.focus();
  }, [selected]);
  const reveal = useCallback((runId: string, launchId: string | null) => {
    if (!RUN_ID_RX.test(runId)) return;
    setRevealing((r) => ({ runId, launchId, n: (r?.n ?? 0) + 1 }));
  }, []);
  const selection = useMemo<RunSelection>(
    () => ({ selected, open, olderApart: true, reveal, revealed, revealCount: revealing?.n ?? 0 }),
    [selected, open, reveal, revealed, revealing],
  );

  useEffect(() => {
    if (moved > 0) detailHeading()?.focus();
  }, [moved]);

  // 5.2 CM: the desk's "open" selects its run (the detail shows; nothing is pressed, the keyboard focus stays where it
  // is). A request made before the page mounted (the shell opens the page for it) is the first selection.
  useEffect(() => {
    useDeskOpen.setState({ request: null }); // (taken by the first selection, if there was one)
    return useDeskOpen.subscribe(({ request }) => {
      if (request === null) return;
      useDeskOpen.setState({ request: null });
      const runId = deskRunNow(request);
      if (runId === null) return;
      trigger.current = null;
      setSelected(runId);
    });
  }, []);

  // "Show in list": once the cards, groups and families holding the run have opened (this render), focus its Launched
  // row (a launched run) or its tree item, else its Details button, else the heading of the card that holds it
  const holds = facts.holds;
  useEffect(() => {
    if (revealing === null) return;
    const scope = lists.current;
    if (scope === null) return;
    const { runId, launchId } = revealing;
    const card = (["launched", "running", "older", "needs"] as const).find((id) => holds[id].has(runId));
    const target =
      (launchId === null
        ? null
        : scope.querySelector<HTMLElement>(`[data-launch="${launchId}"] [${DETAILS_ATTR}]`)) ??
      scope.querySelector<HTMLElement>(`[role="treeitem"][data-run-item="${runId}"]`) ??
      scope.querySelector<HTMLElement>(`[${DETAILS_ATTR}="${runId}"]`) ??
      (card === undefined ? null : document.getElementById(cardTargetId(card)));
    target?.focus(); // (the focus scrolls it into view)
    // (only a new reveal moves the focus: the answers arriving later never do)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [revealing]);

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.defaultPrevented) return;
    if (event.key === "Escape") {
      if (selected === null) return;
      event.preventDefault();
      close();
      return;
    }
    const move = MOVES[event.key];
    const target = event.target as HTMLElement;
    if (move === undefined || !target.hasAttribute(DETAILS_ATTR) || root.current === null) return;
    if (target.closest('[role="tree"]') !== null) return; // B6b: a tree moves its own focus
    // (review R5) the runs on the page, or the children in the detail: never from one into the other
    const scope = target.closest<HTMLElement>(`#${DETAIL_PANEL_ID}`) ?? lists.current;
    if (scope === null) return;
    const all = [...scope.querySelectorAll<HTMLElement>(`[${DETAILS_ATTR}]`)].filter(
      (el) => el.closest('[role="tree"]') === null,
    );
    const index = all.indexOf(target);
    if (index < 0) return;
    event.preventDefault();
    all[move(index, all.length - 1)]?.focus();
  };

  // (M5) a card holding a run A4 highlighted, or the run "Show in list" revealed, is open
  const forces = (id: PageCardId) =>
    (revealed !== null && holds[id].has(revealed)) || highlighted.some((runId) => holds[id].has(runId));
  const attention = section("agents-attention", "Needs you");
  const board = section("agents-status", "Running now"); // (its header: "N live", "· still loading" while partial)
  const shown: PageCardId[] = [
    ...(attention === undefined ? [] : (["needs"] as const)),
    ...(board === undefined ? [] : (["running"] as const)),
    ...(facts.launchedShown ? (["launched"] as const) : []),
    "older",
  ];
  return (
    <>
      <Header
        name="Agents"
        hint={PAGE_HINT}
        editable={false}
        extra={
          <>
            {/* 5.2 FO: the focus switch (the same one as Settings → Notifications) */}
            <FocusControl place="header" />
            {onOpenGrid !== undefined && (
              <Button onClick={onOpenGrid} data-agents-switch="">
                Grid layout
              </Button>
            )}
          </>
        }
      />
      {/* the keyboard handler only routes keys that bubble from the page's own controls (no role of its own) */}
      {/* eslint-disable-next-line jsx-a11y/no-static-element-interactions */}
      <div
        ref={root}
        className={styles["page"]}
        data-detail-open={selected !== null || undefined}
        onKeyDown={onKeyDown}
      >
        <RunSelectionContext value={selection}>
          <div ref={lists} className={styles["lists"]}>
            <JumpRow cards={shown} counts={facts.counts} />
            {attention !== undefined && (
              <PageCard id="needs" count={facts.counts.needs} force={forces("needs")}>
                <Panel definition={attention} privacy={privacy} size={{ w: 12, h: 4 }} />
              </PageCard>
            )}
            {board !== undefined && (
              <PageCard id="running" count={facts.counts.running} force={forces("running")}>
                <PanelView definition={board} source={live} privacy={privacy} size={{ w: 12, h: 6 }} />
              </PageCard>
            )}
            {/* B7: the runs Mission Control launched (shown once there is a launch or a launch repo) */}
            {facts.launchedShown && (
              <PageCard id="launched" count={facts.counts.launched} force={forces("launched")}>
                <LaunchedSection />
              </PageCard>
            )}
            <LoopsSection /> {/* stage 5.1 C6: the Loops card (src/loops) */}
            <TimelineSection /> {/* stage 5.2 U3: the timeline and cost meter (src/timeline) */}
            <PageCard id="older" count={facts.counts.older} force={forces("older")}>
              <OlderSection source={live} />
            </PageCard>
          </div>
          {selected !== null && <RunDetailPanel runId={selected} onClose={close} onOpen={open} />}
        </RunSelectionContext>
      </div>
    </>
  );
}

/** s4-ui: plain links to each card ("Needs you 2 · Running 3 · Launched 41"). A jump opens a closed card and moves the
 * focus to its heading; the hash never changes (there is no hash routing). */
function JumpRow({ cards, counts }: { cards: PageCardId[]; counts: Record<PageCardId, number | null> }) {
  return (
    <nav aria-label="Agents page sections">
      <ul className={styles["jumpRow"]}>
        {cards.map((id) => (
          <li key={id}>
            <a
              href={`#${cardTargetId(id)}`}
              onClick={(event) => {
                event.preventDefault();
                rememberChoice(CARDS_KEY, id, true);
                document.getElementById(cardTargetId(id))?.focus(); // (the focus scrolls it into view)
              }}
            >
              {JUMP_NAMES[id]}
              {counts[id] !== null && (
                <>
                  {" "}
                  <span className={styles["jumpCount"]}>{counts[id]}</span>
                </>
              )}
            </a>
          </li>
        ))}
      </ul>
    </nav>
  );
}
