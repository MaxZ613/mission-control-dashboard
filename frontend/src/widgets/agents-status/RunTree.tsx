import { useCallback, useEffect, useId, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { RUN_ID_RX } from "@/api/agents";
import { useHighlighted } from "@/alerts/highlight";
import { OpenSessionButton } from "@/agents/OpenSessionButton";
import {
  DETAIL_PANEL_ID,
  DETAILS_ATTR,
  useForceKey,
  useForcedRuns,
  useRunSelection,
} from "@/agents/selection";
import { compact } from "@/lib/format";
import { rememberChoice, useChoices } from "@/lib/remembered";
import { useNow } from "../clock";
import styles from "./Agents.module.css";
import { AgentIcon, AgentPill, duration, FamilyLine, secondsNow } from "./common";
import { RunNames } from "./naming";
import tree from "./RunTree.module.css";
import {
  activeInside,
  descendants,
  finishedInside,
  flatten,
  openByDefault,
  type TreeItem,
} from "./treeModel";

/* ---------------------------------------------------------------------------------------------------------------------
 * B6b: the run tree (WAI-ARIA tree pattern). One tab stop per tree (a roving tabindex on the treeitems); the arrow keys
 * move (Down/Up, Home/End), open and close (Right/Left; Left on a closed item goes to its parent); Enter opens the run's
 * details on the Agents page (in the grid it opens or closes the item). A row's own buttons (Open in Claude, Details, the
 * toggle) take no tab stop of their own: Tab from the focused item reaches them, and they leave the tab order again when
 * another item takes the focus. Which families are open is remembered per viewer (localStorage, wrapped).
 * ------------------------------------------------------------------------------------------------------------------- */

export const TREE_STORE_KEY = "mc.agents.tree.v1";
/** The explicit open/close choices remembered per scope (the oldest go first). */
export const MAX_REMEMBERED = 300;
export type TreeScope = "page" | "grid";

/* s4-ui (Draft 2 M4): the storage itself is `lib/remembered.ts`, the same key and behaviour as before. */
function storageKey(scope: TreeScope): string {
  return `${TREE_STORE_KEY}:${scope}`;
}

/** Open state for one scope's trees: the viewer's choice, else the default (page: open when something under it is live
 * or needs the user; grid: closed). A family holding the run a clicked notification was about (A4) is open while the
 * mark lasts, so the mark is never hidden in a closed family. */
export function useTreeOpen(scope: TreeScope) {
  const choices = useChoices(storageKey(scope));
  const highlighted = useForcedRuns(); // s4-ui: and the run "Show in list" revealed (the page only)
  // b9b F2 (planner code review): a family held open by a force can still be closed by the viewer, until the next
  // reason to force (another "Show in list", a new highlight), as useFoldState does for the folds
  const forceKey = useForceKey();
  const [dismissed, setDismissed] = useState<{ key: string; ids: ReadonlySet<string> }>(() => ({
    key: forceKey,
    ids: new Set(),
  }));
  if (dismissed.key !== forceKey) setDismissed({ key: forceKey, ids: new Set() }); // (adjust state on a prop change)
  const isOpen = useCallback(
    (item: TreeItem) =>
      (highlighted.length > 0 && !dismissed.ids.has(item.id) && holdsAny(item, highlighted)) ||
      (choices[item.id] ?? (scope === "page" ? openByDefault(item) : false)),
    [choices, scope, highlighted, dismissed],
  );
  const setOpen = useCallback(
    (item: TreeItem, open: boolean) => {
      if (!open) setDismissed((d) => ({ key: d.key, ids: new Set([...d.ids, item.id]) }));
      else
        setDismissed((d) =>
          d.ids.has(item.id) ? { key: d.key, ids: new Set([...d.ids].filter((id) => id !== item.id)) } : d,
        );
      rememberChoice(storageKey(scope), item.id, open, MAX_REMEMBERED);
    },
    [scope],
  );
  return { isOpen, setOpen };
}

function holdsAny(item: TreeItem, runIds: readonly string[]): boolean {
  return item.children.some((c) => runIds.includes(c.run.run_id) || holdsAny(c, runIds));
}

function DetailsIcon() {
  return (
    <svg
      viewBox="0 0 24 24"
      width="16"
      height="16"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      aria-hidden="true"
    >
      <path d="M9 6l6 6-6 6" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function HideIcon() {
  return (
    <svg
      viewBox="0 0 24 24"
      width="16"
      height="16"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      aria-hidden="true"
    >
      <path
        d="M3 3l18 18M10.6 5.1A9.8 9.8 0 0 1 12 5c5 0 9 4.5 10 7a13 13 0 0 1-3 4.2M6.6 6.6A13 13 0 0 0 2 12c1 2.5 5 7 10 7a9.6 9.6 0 0 0 4.4-1.1M9.9 9.9a3 3 0 0 0 4.2 4.2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

/** B5 + B6a: a row's controls. "Open in Claude" for a desktop session (grid and page); on the Agents page also the
 * Details button that opens the run's detail. 5.3 FX1: on Running now (the tree gets `onHide`), "Hide this run" too,
 * for a run the board can show (not ended): the same hide call and undo as the details' More fold. */
function RowActions({
  item,
  whoId,
  onHide,
}: {
  item: TreeItem;
  whoId: string;
  onHide?: ((runId: string) => void) | undefined;
}) {
  const selection = useRunSelection();
  const { run } = item;
  const selectable = selection !== null && RUN_ID_RX.test(run.run_id);
  const open = selectable && selection.selected === run.run_id;
  const hideable = onHide !== undefined && RUN_ID_RX.test(run.run_id) && run.status !== "ended";
  return (
    <span className={styles["actions"]}>
      <OpenSessionButton desktopId={run.desktop_id} session={run} compact />
      {hideable && (
        <button
          type="button"
          className={styles["details"]}
          data-row-hide=""
          aria-label="Hide this run"
          aria-describedby={whoId}
          title="Hide this run from the board (nothing is deleted)"
          onClick={() => {
            onHide(run.run_id);
          }}
        >
          <HideIcon />
        </button>
      )}
      {selectable && (
        <button
          type="button"
          className={styles["details"]}
          {...{ [DETAILS_ATTR]: run.run_id }}
          aria-label="Run details"
          aria-describedby={whoId}
          aria-expanded={open}
          aria-controls={open ? DETAIL_PANEL_ID : undefined}
          title="Run details"
          onClick={(event) => {
            selection.open(run.run_id, event.currentTarget);
          }}
        >
          <DetailsIcon />
        </button>
      )}
    </span>
  );
}

/** s4-tree-busy (the user's soak request): beside a closed family's own status, how many runs inside it (every level)
 * wait for the user or work, so an idle parent whose subagents still work never reads as an idle family. The parent's
 * pill stays its own. The same words and dot colours as the rows' pills, and the words carry the meaning (not colour
 * only); the comma before it is read only, so the row's name says "… Idle, 2 working inside". Counts only: nothing
 * here is private. Nothing when nothing inside is active. */
function BusyInside({ item }: { item: TreeItem }) {
  const { working, waiting } = useMemo(() => activeInside(item), [item]);
  if (working === 0 && waiting === 0) return null;
  const parts: { tone: "warn" | "ok"; text: string }[] = [];
  if (waiting > 0)
    parts.push({ tone: "warn", text: `${String(waiting)} ${waiting === 1 ? "needs" : "need"} you` });
  if (working > 0) parts.push({ tone: "ok", text: `${String(working)} working` });
  return (
    <span className={tree["busy"]} data-tree-busy="">
      <span className={styles["srOnly"]}>, </span>
      {parts.map((part, i) => (
        <span key={part.tone} className={tree["busyPart"]} data-tone={part.tone}>
          <span aria-hidden="true" className={tree["dot"]} />
          {part.text}
          {i < parts.length - 1 ? ", " : " inside"}
        </span>
      ))}
    </span>
  );
}

/** CS (stage 5.1): beside the "working inside" tag, how many runs inside a closed family have finished ("2 finished
 * inside"): side sessions that report to a live parent are not listed under Your turn, so the tree says they are done. The
 * same outlined tag with the muted dot; the words carry the meaning, and the comma before it is read only, so the row's
 * name says "… Idle, 2 finished inside". Counts only. Nothing when nothing inside has finished. */
function FinishedInside({ item }: { item: TreeItem }) {
  const finished = useMemo(() => finishedInside(item), [item]);
  if (finished === 0) return null;
  return (
    <span className={tree["busy"]} data-tree-finished="">
      <span className={styles["srOnly"]}>, </span>
      <span className={tree["busyPart"]} data-tone="muted">
        <span aria-hidden="true" className={tree["dot"]} />
        {`${String(finished)} finished inside`}
      </span>
    </span>
  );
}

interface TreeContext {
  isOpen: (item: TreeItem) => boolean;
  setOpen: (item: TreeItem, open: boolean) => void;
  activeId: string | null;
  receivedAt: number | null;
  /** 5.3 FX1: the rows offer "Hide this run" (Running now on the Agents page) */
  onHide?: ((runId: string) => void) | undefined;
}

function TreeRow({
  item,
  level,
  posinset,
  setsize,
  ctx,
}: {
  item: TreeItem;
  level: number;
  posinset: number;
  setsize: number;
  ctx: TreeContext;
}) {
  const now = useNow();
  const { run } = item;
  const lit = useHighlighted(run.run_id);
  const whoId = useId();
  const countId = useId();
  const selected = useRunSelection()?.selected === run.run_id;
  const row = useRef<HTMLDivElement>(null);
  const hasChildren = item.children.length > 0;
  const open = hasChildren && ctx.isOpen(item);
  const active = ctx.activeId === item.id;
  const inside = descendants(item);
  // a row's buttons are reached by Tab from its focused item only (Draft 2 M8): out of the tab order otherwise
  useEffect(() => {
    row.current?.querySelectorAll<HTMLElement>("button, a[href]").forEach((el) => {
      el.tabIndex = active && !el.hasAttribute("data-tree-toggle") ? 0 : -1;
    });
  });
  // named from its content, as in the APG treeview. (Review R2: an aria-labelledby of the row's own text fails axe's
  // label-content-name-mismatch, because an open item's visible text holds its children's rows too; the toggle is
  // aria-hidden so its label is not read on every move: Right/Left and aria-expanded do its job for the keyboard.)
  return (
    <li
      role="treeitem"
      tabIndex={active ? 0 : -1}
      aria-level={level}
      aria-posinset={posinset}
      aria-setsize={setsize}
      aria-expanded={hasChildren ? open : undefined}
      aria-selected={selected}
      aria-describedby={hasChildren && !open ? countId : undefined}
      aria-current={lit ? "true" : undefined}
      className={tree["item"]}
      data-tree-id={item.id}
      data-run-item={run.run_id}
      data-highlighted={lit || undefined}
      data-selected={selected || undefined}
      data-stale={run.stale || undefined}
      data-dimmed={item.dimmed || undefined}
    >
      <div
        ref={row}
        className={[tree["row"], lit ? styles["highlight"] : undefined].filter(Boolean).join(" ")}
      >
        {hasChildren ? (
          <button
            type="button"
            className={tree["toggle"]}
            data-tree-toggle=""
            aria-hidden="true"
            tabIndex={-1}
            aria-label={open ? "Hide the runs under it" : `Show the ${String(inside)} runs under it`}
            onClick={() => {
              ctx.setOpen(item, !open);
            }}
          >
            <span aria-hidden="true">{open ? "▾" : "▸"}</span>
          </button>
        ) : (
          <span className={tree["leaf"]} aria-hidden="true" />
        )}
        <AgentIcon kind={run.kind} />
        <div className={[styles["who"], tree["who"]].join(" ")} id={whoId} data-tree-names="">
          <RunNames run={run} prefix={item.label === null ? "" : `${item.label} · `} />
          {item.parentMissing && <span className={tree["note"]}>parent not kept</span>}
          {run.stale && item.dimmed && (
            <span className={styles["srOnly"]}> (older idle, kept for its live child)</span>
          )}
        </div>
        {hasChildren && !open && (
          <span id={countId} className={tree["count"]} title={`${String(inside)} runs under it`}>
            {String(inside)} inside
          </span>
        )}
        {/* the status cells: grid columns on a wide row, a second line on a narrow one */}
        <span className={tree["meta"]}>
          <span className={tree["status"]}>
            <AgentPill
              pill={run.pill}
              background={run.stale ? null : run.background}
              eta={run.stale ? null : run.eta}
              now={now}
              busy // 5.2 FE: a waiting or working row shows its own background work too
            />
            {!run.stale && (run.pill === "idle" || run.pill === "done") && (
              <FamilyLine family={run.family} now={now} />
            )}
            {hasChildren && !open && <BusyInside item={item} />}
            {hasChildren && !open && <FinishedInside item={item} />}
          </span>
          <span className={`mono ${styles["num"] ?? ""}`} title="Time in this status">
            {duration(secondsNow(run.seconds_in_status, ctx.receivedAt, now))}
          </span>
          <span className={`mono ${styles["num"] ?? ""} ${tree["tokens"] ?? ""}`}>
            {compact(run.tokens_today)} tok
          </span>
        </span>
        {/* 5.3 FX1: the hide only on a top-level row (a phone row has no room for it on every level); a run lower
            in a family is still hidden from its details' More fold */}
        <RowActions item={item} whoId={whoId} onHide={level === 1 ? ctx.onHide : undefined} />
      </div>
      {open && (
        <ul role="group" className={tree["group"]}>
          {item.children.map((child, i) => (
            <TreeRow
              key={child.id}
              item={child}
              level={level + 1}
              posinset={i + 1}
              setsize={item.children.length}
              ctx={ctx}
            />
          ))}
        </ul>
      )}
    </li>
  );
}

/** One tree of runs (Running now, Recent pipelines, Older). `scope` picks the remembered open state and the default. */
export function RunTree({
  id,
  items,
  label,
  scope,
  receivedAt,
  onHide,
}: {
  id?: string;
  items: TreeItem[];
  label: string;
  scope: TreeScope;
  receivedAt: number | null;
  /** 5.3 FX1: each row (not ended) gets "Hide this run", which calls this with its run id */
  onHide?: ((runId: string) => void) | undefined;
}) {
  const { isOpen, setOpen } = useTreeOpen(scope);
  const selection = useRunSelection();
  const root = useRef<HTMLUListElement>(null);
  const [focused, setFocused] = useState<string | null>(null);
  const visible = useMemo(() => flatten(items, isOpen), [items, isOpen]);
  const activeId = visible.some((x) => x.id === focused) ? focused : (visible[0]?.id ?? null);

  const parentOf = useMemo(() => {
    const out = new Map<string, TreeItem>();
    const visit = (x: TreeItem) => {
      for (const c of x.children) {
        out.set(c.id, x);
        visit(c);
      }
    };
    items.forEach(visit);
    return out;
  }, [items]);

  const focusItem = (id: string | undefined) => {
    if (id === undefined) return;
    setFocused(id);
    root.current?.querySelector<HTMLElement>(`[data-tree-id="${id}"]`)?.focus();
  };

  const onKeyDown = (event: KeyboardEvent<HTMLUListElement>) => {
    const target = event.target as HTMLElement;
    if (target.getAttribute("role") !== "treeitem") return; // a row's own button handles its keys
    const id = target.dataset["treeId"];
    const index = visible.findIndex((x) => x.id === id);
    const current = visible[index];
    if (current === undefined) return;
    const hasChildren = current.children.length > 0;
    const open = hasChildren && isOpen(current);
    switch (event.key) {
      case "ArrowDown":
        focusItem(visible[index + 1]?.id);
        break;
      case "ArrowUp":
        focusItem(visible[index - 1]?.id);
        break;
      case "Home":
        focusItem(visible[0]?.id);
        break;
      case "End":
        focusItem(visible[visible.length - 1]?.id);
        break;
      case "ArrowRight":
        if (hasChildren && !open) setOpen(current, true);
        else if (open) focusItem(current.children[0]?.id);
        break;
      case "ArrowLeft":
        if (open) setOpen(current, false);
        else focusItem(parentOf.get(current.id)?.id);
        break;
      case "Enter":
        if (selection !== null && RUN_ID_RX.test(current.run.run_id))
          selection.open(current.run.run_id, target);
        else if (hasChildren) setOpen(current, !open);
        break;
      default:
        return;
    }
    event.preventDefault();
  };

  const ctx: TreeContext = { isOpen, setOpen, activeId, receivedAt, onHide };
  return (
    <ul
      ref={root}
      id={id}
      role="tree"
      aria-label={label}
      className={tree["tree"]}
      onKeyDown={onKeyDown}
      onFocus={(event) => {
        const item = (event.target as HTMLElement).closest<HTMLElement>('[role="treeitem"]');
        const id = item?.dataset["treeId"];
        if (id !== undefined && id !== focused) setFocused(id);
      }}
    >
      {items.map((item, i) => (
        <TreeRow key={item.id} item={item} level={1} posinset={i + 1} setsize={items.length} ctx={ctx} />
      ))}
    </ul>
  );
}
