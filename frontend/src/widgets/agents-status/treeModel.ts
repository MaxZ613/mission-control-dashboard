import type { AgentRun, AgentsLive, EdgeKind, LiveTree, Pipeline, TreeEdge, TreeNode } from "@/api/agents";

/**
 * B6b: the indented run tree, built from the live answer's nodes and typed edges (docs/briefs/s4-b6b-tree.md). Pure.
 *
 * - The tree parent is the FAMILY edge (subagent, side session, fork; a `resume` only when the run's own link says so).
 *   Pipeline edges (pipeline_next, a launcher resume) only order a pipeline's steps, so no run has two parents.
 * - A pipeline is one group headed by its implementer's run (`root`); the later steps hang under it, in launch order,
 *   after the head's own family.
 * - Sections: Running now (a family with a run on the board, or a pipeline with a running step), Recent pipelines (the
 *   other pipelines), Older (the stale idle runs). Ended runs show only as the dimmed ancestor of a live run or as a
 *   pipeline step, as on the board before.
 * - An older server sends no tree, and a row can be missing from it (the 500-node cut): those rows come from `groups`
 *   and `older` (their nesting turned into edges), so nothing the board lists is ever lost.
 */

export type TreeRun = Omit<AgentRun, "children"> &
  Partial<Pick<TreeNode, "pipeline_id" | "step" | "fix_round" | "verdict">>;

export interface TreeItem {
  /** The run id (unique within a section). */
  id: string;
  run: TreeRun;
  /** How it hangs under its parent: "subagent", "side session", "fork", "resumed", or its pipeline step. */
  label: string | null;
  /** An ended or stale run kept for its live family (or an ended pipeline step). */
  dimmed: boolean;
  /** It names a parent this answer does not hold (pruned, never seen, or cut). */
  parentMissing: boolean;
  /** On the board (a live run), so its family opens by default on the page. */
  live: boolean;
  /** Waiting for the user, or failed. */
  needsYou: boolean;
  children: TreeItem[];
}

export interface TreeSections {
  running: TreeItem[];
  recent: TreeItem[];
  older: TreeItem[];
  /** Nodes the server left out of its answer (cut.left_out). */
  leftOut: number;
}

const FAMILY_KINDS: ReadonlySet<EdgeKind> = new Set<EdgeKind>([
  "subagent",
  "side_session",
  "fork",
  "iteration",
]);
const LINK_KIND: Record<string, EdgeKind> = {
  subagent: "subagent",
  "side-session": "side_session",
  fork: "fork",
  resume: "resume",
  iteration: "iteration", // B8b: a script loop's iteration
};
const LINK_LABEL: Record<string, string> = {
  subagent: "subagent",
  "side-session": "side session",
  fork: "fork",
  resume: "resumed",
  iteration: "iteration",
};

/** The small label of a run's link ("subagent", "side session", "fork", "resumed"). */
export function linkLabel(link: string | null): string | null {
  return link === null ? null : (LINK_LABEL[link] ?? link.replaceAll("-", " "));
}

/** A pipeline step's name: "implementer", "second review" (", round 1" after a fix round), "fix round 1". */
export function stepLabel(step: string | null, fixRound: number | null): string | null {
  if (step === null) return null;
  const round = fixRound ?? 0;
  if (step === "implementer") return "implementer";
  if (step === "second-reviewer")
    return round > 0 ? `second review, round ${String(round)}` : "second review";
  if (step === "fix-round") return `fix round ${String(Math.max(1, round))}`;
  if (step === "stage-end-checks") return "stage-end checks";
  return step.replaceAll("-", " ");
}

/** The tree an older server would have served: the board's nesting as nodes and edges (no pipelines). */
export function treeFromRows(live: Pick<AgentsLive, "groups" | "older">): LiveTree {
  const nodes: TreeNode[] = [];
  const edges: TreeEdge[] = [];
  const seen = new Set<string>();
  const add = (run: AgentRun, parent: string | null) => {
    if (seen.has(run.run_id)) return;
    seen.add(run.run_id);
    const { children, ...fields } = run;
    nodes.push({ ...fields, pipeline_id: null, step: null, fix_round: null, verdict: null });
    if (parent !== null)
      edges.push({ from: parent, to: run.run_id, kind: LINK_KIND[run.link ?? ""] ?? "subagent" });
    for (const child of children) add(child, run.run_id);
  };
  for (const group of live.groups) for (const run of group.runs) add(run, null);
  for (const run of live.older) add(run, null);
  return { nodes, edges, pipelines: [], cut: { left_out: 0, cycles: 0 } };
}

function walkRows(runs: AgentRun[], into: Set<string>) {
  for (const run of runs) {
    into.add(run.run_id);
    walkRows(run.children, into);
  }
}

const bySince = (a: TreeRun, b: TreeRun) =>
  (a.since ?? "").localeCompare(b.since ?? "") || a.run_id.localeCompare(b.run_id);

/** The live answer's three sections, as trees. */
export function buildSections(live: AgentsLive): TreeSections {
  const served = live.tree ?? treeFromRows(live);
  const nodes = new Map<string, TreeRun>(served.nodes.map((n) => [n.run_id, n]));
  const edges = [...served.edges];
  // the board's rows the tree lacks (an older server, the cut, a patched answer): from the rows themselves
  const fallback = treeFromRows(live);
  const added = new Set<string>();
  for (const node of fallback.nodes)
    if (!nodes.has(node.run_id)) {
      nodes.set(node.run_id, node);
      added.add(node.run_id);
    }
  for (const edge of fallback.edges) if (added.has(edge.to)) edges.push(edge);

  const onBoard = new Set<string>();
  for (const group of live.groups) walkRows(group.runs, onBoard);
  const older = new Set(live.older.map((r) => r.run_id));

  // the tree parent: the family edge (one per run; the first wins if a server ever sent two)
  const parent = new Map<string, string>();
  for (const edge of edges) {
    const child = nodes.get(edge.to);
    if (child === undefined || !nodes.has(edge.from) || parent.has(edge.to) || edge.from === edge.to)
      continue;
    const family = FAMILY_KINDS.has(edge.kind) || (edge.kind === "resume" && child.link === "resume");
    if (family && !closesLoop(parent, edge.from, edge.to)) parent.set(edge.to, edge.from);
  }
  const kids = new Map<string, string[]>();
  for (const [child, from] of parent) kids.set(from, [...(kids.get(from) ?? []), child]);

  // pipelines: the head, then its later steps
  const stepOf = new Map<string, { pipeline: Pipeline; index: number }>();
  const heads = new Map<string, Pipeline>();
  for (const pipeline of served.pipelines) {
    const known = pipeline.steps.filter((s) => s.run_id !== null && nodes.has(s.run_id));
    const head =
      pipeline.root !== null && nodes.has(pipeline.root) ? pipeline.root : (known[0]?.run_id ?? null);
    if (head === null) continue;
    heads.set(head, pipeline);
    pipeline.steps.forEach((s, index) => {
      if (s.run_id !== null && nodes.has(s.run_id)) stepOf.set(s.run_id, { pipeline, index });
    });
  }

  const item = (
    id: string,
    label: string | null,
    path: Set<string>,
    keep: (id: string) => boolean,
  ): TreeItem => {
    const run = nodes.get(id) as TreeRun;
    const inner = new Set(path).add(id);
    const own = (kids.get(id) ?? [])
      .filter((c) => !inner.has(c) && keep(c))
      .map((c) => nodes.get(c) as TreeRun)
      .sort(bySince)
      // (review R5) a pipeline step with a family parent (a fork) keeps its step's name
      .map((c) =>
        item(
          c.run_id,
          stepOf.has(c.run_id) ? stepLabel(c.step ?? null, c.fix_round ?? null) : linkLabel(c.link),
          inner,
          keep,
        ),
      );
    const pipeline = heads.get(id);
    const later =
      pipeline === undefined
        ? []
        : pipeline.steps
            .filter(
              (s) => s.run_id !== null && s.run_id !== id && nodes.has(s.run_id) && !parent.has(s.run_id),
            )
            .filter((s) => !inner.has(s.run_id as string))
            .map((s) => {
              const step = nodes.get(s.run_id as string) as TreeRun;
              return item(step.run_id, stepLabel(s.step, s.fix_round), inner, keep);
            });
    const children = [...own, ...later];
    return {
      id,
      run,
      label,
      dimmed: run.status === "ended" || run.stale,
      parentMissing: run.link !== null && !parent.has(id) && !stepOf.has(id),
      live: onBoard.has(id),
      needsYou: run.pill === "waiting" || run.pill === "failed",
      children,
    };
  };

  // which runs each section keeps
  const boardOrRunning = (id: string): boolean => onBoard.has(id) || stepOf.has(id);
  // a pipeline step's own family nests under it, ended or not (the brief: "each step's own family nests under it")
  const underStep = (id: string): boolean => {
    let up = parent.get(id);
    for (let hops = 0; up !== undefined && hops < 64; hops++) {
      if (stepOf.has(up)) return true;
      up = parent.get(up);
    }
    return false;
  };
  const keepRunning = (id: string): boolean =>
    boardOrRunning(id) || underStep(id) || (kids.get(id) ?? []).some((c) => keepRunning(c));
  const hangsUnderHead = (id: string) => {
    const step = stepOf.get(id);
    if (step === undefined || parent.has(id)) return false;
    const head = [...heads].find(([, p]) => p === step.pipeline)?.[0];
    return head !== undefined && head !== id;
  };
  const roots = [...nodes.keys()].filter((id) => !parent.has(id) && !hangsUnderHead(id));
  const groupOrder = new Map<string, number>();
  live.groups.forEach((g, i) => {
    const ids = new Set<string>();
    walkRows(g.runs, ids);
    for (const id of ids) if (!groupOrder.has(id)) groupOrder.set(id, i);
  });

  const running: TreeItem[] = [];
  const recent: TreeItem[] = [];
  for (const id of roots) {
    const pipeline = heads.get(id);
    if (pipeline === undefined && !keepRunning(id)) continue; // ended, or Older's own
    const head = nodes.get(id) as TreeRun;
    const label =
      pipeline === undefined ? linkLabel(head.link) : stepLabel(head.step ?? null, head.fix_round ?? null);
    const built = item(id, label, new Set(), keepRunning);
    const isRunning =
      pipeline === undefined || pipeline.steps.some((s) => s.state === "running") || anyLive(built);
    (isRunning ? running : recent).push(built);
  }
  const first = (t: TreeItem): number => {
    let best = Number.MAX_SAFE_INTEGER;
    const visit = (x: TreeItem) => {
      best = Math.min(best, groupOrder.get(x.id) ?? Number.MAX_SAFE_INTEGER);
      x.children.forEach(visit);
    };
    visit(t);
    return best;
  };
  running.sort((a, b) => first(a) - first(b) || bySince(a.run, b.run));
  const pipelineIndex = (t: TreeItem) => served.pipelines.indexOf(heads.get(t.id) as Pipeline);
  recent.sort((a, b) => pipelineIndex(a) - pipelineIndex(b));

  // Older: the stale idle runs, nested only under another older run
  const keepOlder = (id: string) => older.has(id);
  const olderRoots = live.older
    .map((r) => r.run_id)
    .filter((id) => nodes.has(id) && !(parent.has(id) && older.has(parent.get(id) as string)));
  // (every Older run is stale: none is dimmed against the others)
  const undim = (x: TreeItem): TreeItem => ({ ...x, dimmed: false, children: x.children.map(undim) });
  const olderItems = olderRoots.map((id) =>
    undim(item(id, linkLabel(nodes.get(id)?.link ?? null), new Set(), keepOlder)),
  );
  return { running, recent, older: olderItems, leftOut: served.cut.left_out };
}

/** 5.2 SY: the Finished fold's items, one flat row per done session (`live.finished`, newest first), each with its link
 * label ("side session"); never dimmed, never "needs you". */
export function finishedItems(live: Pick<AgentsLive, "finished">): TreeItem[] {
  const toItem = (r: AgentRun): TreeItem => {
    const { children, ...run } = r; // (the server serves these rows flat: no children)
    return {
      id: r.run_id,
      run,
      label: linkLabel(r.link),
      dimmed: false,
      parentMissing: false,
      live: false,
      needsYou: false,
      children: children.map(toItem),
    };
  };
  return live.finished.map(toItem);
}

function anyLive(item: TreeItem): boolean {
  return item.live || item.children.some(anyLive);
}

function closesLoop(parent: Map<string, string>, from: string, to: string): boolean {
  let node: string | undefined = from;
  for (let hops = 0; node !== undefined && hops < 64; hops++) {
    if (node === to) return true;
    node = parent.get(node);
  }
  return node !== undefined;
}

/** Every item of a forest, depth first (the keyboard's order when everything is open). */
export function flatten(items: TreeItem[], open: (item: TreeItem) => boolean): TreeItem[] {
  const out: TreeItem[] = [];
  const visit = (x: TreeItem) => {
    out.push(x);
    if (x.children.length > 0 && open(x)) x.children.forEach(visit);
  };
  items.forEach(visit);
  return out;
}

/** How many runs an item holds (every level below it). */
export function descendants(item: TreeItem): number {
  return item.children.reduce((sum, c) => sum + 1 + descendants(c), 0);
}

/** Page default: a family opens when something under it is live or needs the user; closed otherwise. */
export function openByDefault(item: TreeItem): boolean {
  const below = (x: TreeItem): boolean => x.children.some((c) => c.live || c.needsYou || below(c));
  return below(item);
}

/** s4-tree-busy: how many runs below an item (every level) are working, and how many wait for the user. A closed family
 * says so beside its own status, so an idle parent whose subagents still work never looks like an idle family. A failed
 * run is not counted: it is over (its own pill and the Needs you list show it), and nothing in it is busy. */
export function activeInside(item: TreeItem): { working: number; waiting: number } {
  const out = { working: 0, waiting: 0 };
  const visit = (x: TreeItem) => {
    for (const c of x.children) {
      if (c.run.pill === "working") out.working++;
      else if (c.run.pill === "waiting") out.waiting++;
      visit(c);
    }
  };
  visit(item);
  return out;
}

/** CS (stage 5.1): how many runs below an item (every level) have finished: idle (their turn is over: a side session that
 * reported back to its parent, a session waiting for its next prompt) or ended. A closed family says so beside the
 * "working inside" tag, since a side session with a live parent is no longer listed under Your turn. A failed run is not
 * counted (its own pill and the Needs you list show it), nor a working or waiting one (activeInside counts those). */
export function finishedInside(item: TreeItem): number {
  let out = 0;
  const visit = (x: TreeItem) => {
    for (const c of x.children) {
      if (c.run.pill === "idle" || c.run.pill === "ended" || c.run.pill === "done") out++; // (5.2 SY: + done)
      visit(c);
    }
  };
  visit(item);
  return out;
}
