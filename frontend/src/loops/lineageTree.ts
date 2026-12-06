import { NOT_RECORDED, type Lineage, type LineageEntry } from "./api";
import { runOrdinals } from "./words";

/*
 * 5.2 U1: the lineage answer as a tree (plan §4). A version's id is commit plus harness tree, so a version seen in two
 * runs is already one entry with two appearances: the tree never splits it. Edges are the entries' `parent_id`; a version
 * whose parent is not recorded, archived or not in this answer is a root. Bad data cannot lose a version: anything a walk
 * from the roots never reaches (a parent cycle) becomes a root too. Turned-down children are kept apart per parent, so
 * the page can fold them ("3 turned down").
 */

export interface HistoryNode {
  entry: LineageEntry;
  /** the children that were not turned down, oldest number first */
  children: HistoryNode[];
  /** the turned-down children (each with its own subtree), oldest number first */
  turnedDown: HistoryNode[];
}

export interface HistoryModel {
  roots: HistoryNode[];
  /** the live version's line, oldest first (its root to the live version); empty when nothing is live */
  liveLine: LineageEntry[];
  live: LineageEntry | null;
  /** numbers more than one version carries (runs numbered from 1 before D1): their names add the run */
  shared: Set<number>;
  ordinals: Map<string, number>;
  /** every entry placed in the tree, once */
  placed: number;
}

function byNumber(a: LineageEntry, b: LineageEntry): number {
  const na = a.number ?? Number.POSITIVE_INFINITY;
  const nb = b.number ?? Number.POSITIVE_INFINITY;
  if (na !== nb) return na < nb ? -1 : 1;
  return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
}

export function buildHistory(lineage: Pick<Lineage, "entries" | "active">): HistoryModel {
  const entries = lineage.entries;
  const byId = new Map(entries.map((e) => [e.id, e]));
  const parentOf = (e: LineageEntry): string | null =>
    e.parent_id === null || e.parent_id === NOT_RECORDED || !byId.has(e.parent_id) || e.parent_id === e.id
      ? null
      : e.parent_id;
  const kids = new Map<string, LineageEntry[]>();
  for (const e of entries) {
    const p = parentOf(e);
    if (p !== null) kids.set(p, [...(kids.get(p) ?? []), e]);
  }

  // the live line first: from the live version up its parents (a cycle stops the walk)
  const live = lineage.active === null ? null : (byId.get(lineage.active) ?? null);
  const liveLine: LineageEntry[] = [];
  for (let e = live, seen = new Set<string>(); e !== null && !seen.has(e.id);) {
    seen.add(e.id);
    liveLine.unshift(e);
    const p = parentOf(e);
    e = p === null ? null : (byId.get(p) ?? null);
  }

  const placedIds = new Set<string>();
  // review 1: a version on the live line is never folded away, even one turned down (a card replaced by a newer card
  // built on it is "rejected", and the live version can descend from it)
  const onLine = new Set(liveLine.map((e) => e.id));
  const build = (e: LineageEntry): HistoryNode => {
    placedIds.add(e.id);
    const node: HistoryNode = { entry: e, children: [], turnedDown: [] };
    for (const c of [...(kids.get(e.id) ?? [])].sort(byNumber)) {
      if (placedIds.has(c.id)) continue;
      (c.state === "rejected" && !onLine.has(c.id) ? node.turnedDown : node.children).push(build(c));
    }
    return node;
  };
  const liveRoot = liveLine[0]?.id;
  const rootEntries = entries
    .filter((e) => parentOf(e) === null)
    .sort((a, b) => (a.id === liveRoot ? -1 : b.id === liveRoot ? 1 : byNumber(a, b)));
  const roots = rootEntries.map(build);
  // a parent cycle leaves versions no root reaches: each becomes a root, so nothing is lost
  for (const e of [...entries].sort(byNumber)) if (!placedIds.has(e.id)) roots.push(build(e));

  const counts = new Map<number, number>();
  for (const e of entries) if (e.number !== null) counts.set(e.number, (counts.get(e.number) ?? 0) + 1);
  const shared = new Set([...counts].filter(([, n]) => n > 1).map(([n]) => n));
  return { roots, liveLine, live, shared, ordinals: runOrdinals(entries), placed: placedIds.size };
}

/** The live line as the summary shows it: all of it when short, else its start, a count, and the newest three. */
export function foldLine(line: readonly LineageEntry[], keep = 3): (LineageEntry | { between: number })[] {
  if (line.length <= keep + 2) return [...line];
  const first = line[0];
  const rest = line.slice(-keep);
  return first === undefined ? rest : [first, { between: line.length - 1 - keep }, ...rest];
}
