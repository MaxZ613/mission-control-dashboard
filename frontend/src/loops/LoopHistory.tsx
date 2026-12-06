import { useId, type ReactNode } from "react";
import { Button } from "@/ui";
import type { PrivacyLevel } from "@/widgets/privacy";
import { NOT_RECORDED, useLineage, type LineageEntry, type LoopDetail } from "./api";
import { buildHistory, foldLine, type HistoryModel, type HistoryNode } from "./lineageTree";
import styles from "./loops.module.css";
import {
  appearancesText,
  bestCheckText,
  editText,
  HISTORY_WORDS,
  lineageStateWord,
  versionName,
  wasLive,
} from "./words";

/*
 * 5.2 U1 (plan §4): the loop's version history from the lasting lineage (D1's read route). Levels (plan §3 UI rule):
 * - glance: the heading's count ("41 versions"), nothing else;
 * - summary: the live line, its start to the live version, each with its number, state word and best check score, and
 *   "Start a new run from version N" (setup opens on this repo with the live version as the start; Hello as always);
 * - detail: the whole tree in a fold, turned-down children folded per parent ("3 turned down"); a version that was once
 *   live but is not now shows a disabled start button with the reason (the start route takes only the live version).
 * Numbers, counts and the collector's fixed labels only, the same at every privacy level (plan §11): no path, no edit
 * text, no hash. A field the record never had says "not recorded".
 */

/** the indent steps the tree draws (12 px each); a deeper version says which version it came from instead */
export const MAX_INDENT = 5;

export function LoopHistory({
  detail,
  privacy,
  onStartFrom,
}: {
  detail: LoopDetail;
  privacy: PrivacyLevel;
  /** opens guided setup on this repo with the live version as the start; absent: no start button */
  onStartFrom?: ((repo: string) => void) | undefined;
}) {
  const repo = detail.promotion?.repo ?? null;
  const query = useLineage(repo, privacy, detail.status !== "stopped");
  const headId = useId();
  if (repo === null) return null;
  const lineage = query.data;
  const model = lineage === undefined ? null : buildHistory(lineage);
  // older versions whose record does not say whether they were live: said once for the tree, not on every node
  const unknownLive =
    lineage?.entries.filter((e) => e.state === "retired" && e.was_active === NOT_RECORDED).length ?? 0;
  // a history that can't be read has no count to give (never "0 versions" beside "could not be read")
  const count =
    lineage === undefined || !lineage.readable ? null : lineage.total_entries + lineage.archived_count;
  return (
    <section aria-labelledby={headId} className={styles["history"]} data-history="">
      <h4 id={headId} className={styles["subhead"]}>
        {HISTORY_WORDS.heading}
        {count !== null && <span data-history-count="">{` · ${HISTORY_WORDS.count(count)}`}</span>}
      </h4>
      {lineage === undefined || model === null ? (
        query.isError ? (
          <p role="alert" className={styles["problem"]}>
            {HISTORY_WORDS.unreadable}
          </p>
        ) : (
          <p className={styles["muted"]}>{HISTORY_WORDS.loading}</p>
        )
      ) : (
        <>
          {lineage.history_incomplete && (
            <p className={styles["notice"]} data-history-incomplete="">
              {HISTORY_WORDS.incomplete}
            </p>
          )}
          {lineage.entries.length === 0 ? (
            <p className={styles["muted"]}>
              {lineage.readable ? HISTORY_WORDS.empty : HISTORY_WORDS.unreadable}
            </p>
          ) : (
            <>
              <LiveLine model={model} detail={detail} activeId={lineage.active} />
              {model.live !== null && onStartFrom !== undefined && (
                <div className={styles["confirm"]}>
                  <Button
                    data-start-from-live=""
                    onClick={() => {
                      onStartFrom(repo);
                    }}
                  >
                    {HISTORY_WORDS.startFrom(model.live.number)}
                  </Button>
                </div>
              )}
              <details className={styles["details"]} data-fold="history-tree">
                <summary>
                  {HISTORY_WORDS.tree(lineage.entries.length, count ?? lineage.entries.length)}
                </summary>
                <ul className={styles["tree"]} aria-label={HISTORY_WORDS.treeLabel}>
                  {model.roots.map((root) => (
                    <Branch
                      key={root.entry.id}
                      node={root}
                      level={1}
                      indent={0}
                      parent={null}
                      model={model}
                      detail={detail}
                      startable={onStartFrom !== undefined}
                    />
                  ))}
                </ul>
                {unknownLive > 0 && (
                  <p className={styles["muted"]} data-history-unknown-live="">
                    {HISTORY_WORDS.unknownLive(unknownLive)}
                  </p>
                )}
                {lineage.archived_count > 0 && (
                  <p className={styles["muted"]} data-history-archived="">
                    {HISTORY_WORDS.archived(lineage.archived_count)}
                  </p>
                )}
                {lineage.truncated > 0 && (
                  <p className={styles["muted"]} data-history-truncated="">
                    {HISTORY_WORDS.truncated(lineage.truncated)}
                  </p>
                )}
              </details>
            </>
          )}
        </>
      )}
    </section>
  );
}

/** The summary level: the live line, oldest first (folded in the middle when long). */
function LiveLine({
  model,
  detail,
  activeId,
}: {
  model: HistoryModel;
  detail: LoopDetail;
  activeId: string | null;
}) {
  if (model.live === null)
    return (
      <p className={styles["muted"]} data-live-line="none">
        {activeId === null ? HISTORY_WORDS.noLive : HISTORY_WORDS.liveMissing}
      </p>
    );
  return (
    <ol className={styles["liveLine"]} aria-label={HISTORY_WORDS.liveLine} data-live-line="">
      {foldLine(model.liveLine).map((item) =>
        "between" in item ? (
          <li key="between" data-between={item.between}>
            <span className={styles["liveBetween"]}>{HISTORY_WORDS.between(item.between)}</span>
          </li>
        ) : (
          <li key={item.id} data-state={item.state}>
            <span className={styles["liveNode"]}>{nodeText(item, model, detail)}</span>
          </li>
        ),
      )}
    </ol>
  );
}

function nameOf(entry: LineageEntry, model: HistoryModel): string {
  return versionName(entry, entry.number !== null && model.shared.has(entry.number), model.ordinals);
}

function nodeText(entry: LineageEntry, model: HistoryModel, detail: LoopDetail): string {
  return [
    nameOf(entry, model),
    lineageStateWord(entry),
    bestCheckText(entry, detail.loop.direction, detail.labels.check),
  ].join(" · ");
}

/**
 * A node and, after it, its subtree (a flat list: aria-level carries the depth). Every child is indented one step under
 * its parent, up to MAX_INDENT steps; past that a node says which version it came from, so the shape still reads.
 */
function Branch({
  node,
  level,
  indent,
  parent,
  model,
  detail,
  startable,
}: {
  node: HistoryNode;
  level: number;
  /** the indent steps this node would take (shown capped at MAX_INDENT) */
  indent: number;
  /** its parent's entry (null for a root) */
  parent: LineageEntry | null;
  model: HistoryModel;
  detail: LoopDetail;
  startable: boolean;
}): ReactNode {
  return (
    <>
      <Node
        node={node}
        level={level}
        indent={indent}
        parent={parent}
        model={model}
        detail={detail}
        startable={startable}
      />
      {/* review 4: a node's turn-down fold comes right after it, before its kept children's subtrees */}
      {node.turnedDown.length > 0 && (
        <li
          aria-level={level + 1}
          data-indent={Math.min(MAX_INDENT, indent + 1)}
          className={styles["treeItem"]}
          data-turned-down=""
        >
          <details className={styles["details"]} data-fold="turned-down">
            <summary>
              {HISTORY_WORDS.turnedDown(node.turnedDown.length)}
              {/* past the drawn indent a fold names its version too (two folds there would read alike) */}
              {indent + 1 > MAX_INDENT && ` (${fromText(node.entry, model)})`}
            </summary>
            <ul className={styles["tree"]}>
              {node.turnedDown.map((c) => (
                <Branch
                  key={c.entry.id}
                  node={c}
                  level={level + 1}
                  indent={0}
                  parent={null}
                  model={model}
                  detail={detail}
                  startable={startable}
                />
              ))}
            </ul>
          </details>
        </li>
      )}
      {node.children.map((c) => (
        <Branch
          key={c.entry.id}
          node={c}
          level={level + 1}
          indent={indent + 1}
          parent={node.entry}
          model={model}
          detail={detail}
          startable={startable}
        />
      ))}
    </>
  );
}

/** "from version 2, run 1" (no brackets inside the node's own brackets) */
function fromText(entry: LineageEntry, model: HistoryModel): string {
  return `from ${nameOf(entry, model)
    .toLowerCase()
    .replace(/ \((run [^)]+)\)$/, ", $1")}`;
}

function Node({
  node,
  level,
  indent,
  parent,
  model,
  detail,
  startable,
}: {
  node: HistoryNode;
  level: number;
  indent: number;
  parent: LineageEntry | null;
  model: HistoryModel;
  detail: LoopDetail;
  startable: boolean;
}) {
  const reasonId = useId();
  const e = node.entry;
  const capped = indent > MAX_INDENT && parent !== null;
  const extra = [
    capped ? fromText(parent, model) : null,
    appearancesText(e),
    editText(e.edit),
    e.parent_id === NOT_RECORDED ? "parent not recorded" : null,
  ].filter((x): x is string => x !== null);
  // the start route takes only the live version: a version that was live before shows why it can't be a start
  const blockedStart = startable && wasLive(e) && e.state !== "active";
  return (
    <li
      aria-level={level}
      data-indent={Math.min(MAX_INDENT, indent)}
      className={styles["treeItem"]}
      data-version-id={e.id}
      data-state={e.state}
    >
      <span data-node-text="">{nodeText(e, model, detail)}</span>
      {extra.length > 0 && <span className={styles["muted"]}>{` (${extra.join("; ")})`}</span>}
      {blockedStart && (
        <span className={styles["treeStart"]}>
          <Button disabled aria-describedby={reasonId}>
            {HISTORY_WORDS.startFrom(e.number)}
          </Button>
          <span id={reasonId} className={styles["muted"]}>
            {HISTORY_WORDS.startNotLive(e.number)}
          </span>
        </span>
      )}
    </li>
  );
}
