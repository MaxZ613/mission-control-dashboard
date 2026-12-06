import { describe, expect, it } from "vitest";
import type {
  AgentRun,
  AgentsLive,
  LiveTree,
  Pipeline,
  PipelineStep,
  TreeEdge,
  TreeNode,
} from "@/api/agents";
import { liveBody, run, treeNode } from "@/test/agents";
import {
  buildSections,
  descendants,
  flatten,
  linkLabel,
  openByDefault,
  stepLabel,
  treeFromRows,
  type TreeItem,
} from "./treeModel";

/* B6b: the indented run tree built from the live answer's nodes and typed edges (pure). */

const id = (n: number) => `0b6b0000-0000-4000-8000-${n.toString(16).padStart(12, "0")}`;
const LAUNCH = (n: number) => `1b6b0000-0000-4000-8000-${n.toString(16).padStart(12, "0")}`;
const PIPE = "2b6b0000-0000-4000-8000-000000000001";

const node = (overrides: Partial<TreeNode> & { run_id: string }): TreeNode => treeNode(overrides);

function step(n: number, overrides: Partial<PipelineStep> = {}): PipelineStep {
  return {
    checks_passed: null,
    launch_id: LAUNCH(n),
    run_id: id(n),
    step: "implementer",
    fix_round: 0,
    verdict: null,
    state: "finished",
    launched_at: null,
    ended_at: null,
    seconds: 60,
    ...overrides,
  };
}

function tree(nodes: TreeNode[], edges: TreeEdge[] = [], pipelines: Pipeline[] = [], leftOut = 0): LiveTree {
  return { nodes, edges, pipelines, cut: { left_out: leftOut, cycles: 0 } };
}

function withTree(runs: AgentRun[], t: LiveTree, older: AgentRun[] = []): AgentsLive {
  return { ...liveBody(runs, {}, older), tree: t };
}

/** "label|run id" per item, nested as arrays: the shape of a forest. */
function shape(items: TreeItem[]): unknown[] {
  return items.map((x) => (x.children.length === 0 ? x.id : [x.id, shape(x.children)]));
}

describe("treeModel: labels", () => {
  it("names a link and a pipeline step in words", () => {
    expect(linkLabel(null)).toBeNull();
    expect(linkLabel("subagent")).toBe("subagent");
    expect(linkLabel("side-session")).toBe("side session");
    expect(linkLabel("fork")).toBe("fork");
    expect(linkLabel("resume")).toBe("resumed");
    expect(linkLabel("some-new-link")).toBe("some new link");
    expect(stepLabel(null, null)).toBeNull();
    expect(stepLabel("implementer", 0)).toBe("implementer");
    expect(stepLabel("second-reviewer", 0)).toBe("second review");
    expect(stepLabel("second-reviewer", 2)).toBe("second review, round 2");
    expect(stepLabel("fix-round", 1)).toBe("fix round 1");
    expect(stepLabel("fix-round", 0)).toBe("fix round 1"); // a fix round is never round 0
    expect(stepLabel("stage-end-checks", 0)).toBe("stage-end checks");
  });
});

describe("treeModel: an older server (no tree)", () => {
  it("turns the board's nesting into nodes and edges, and builds the same nesting from them", () => {
    const child = run({ run_id: id(2), link: "side-session" });
    const live = liveBody([run({ run_id: id(1), children: [child] }), run({ run_id: id(3) })]);
    const t = treeFromRows(live);
    expect(t.nodes.map((n) => n.run_id)).toEqual([id(1), id(2), id(3)]);
    expect(t.edges).toEqual([{ from: id(1), to: id(2), kind: "side_session" }]);
    const sections = buildSections(live);
    expect(shape(sections.running)).toEqual([[id(1), [id(2)]], id(3)]);
    expect(sections.running[0]?.children[0]?.label).toBe("side session");
    expect(sections.recent).toEqual([]);
  });

  it("a board row the tree lacks (the 500-node cut, a patched answer) still shows, with its nesting", () => {
    const child = run({ run_id: id(2), link: "subagent" });
    const live = withTree(
      [run({ run_id: id(1), children: [child] }), run({ run_id: id(5) })],
      tree([node({ run_id: id(5) })]),
    );
    expect(shape(buildSections(live).running)).toEqual([[id(1), [id(2)]], id(5)]);
  });
});

describe("treeModel: families", () => {
  it("hangs each run under its family parent, at any depth, oldest first", () => {
    const nodes = [1, 2, 3, 4, 5].map((n) =>
      node({ run_id: id(n), since: `2026-11-20T10:0${String(n)}:00Z` }),
    );
    const edges: TreeEdge[] = [
      { from: id(1), to: id(3), kind: "fork" },
      { from: id(1), to: id(2), kind: "subagent" },
      { from: id(2), to: id(4), kind: "subagent" },
      { from: id(4), to: id(5), kind: "side_session" },
    ];
    const runs = nodes.map((n) => run({ run_id: n.run_id, since: n.since }));
    const sections = buildSections(withTree(runs, tree(nodes, edges)));
    expect(shape(sections.running)).toEqual([[id(1), [[id(2), [[id(4), [id(5)]]]], id(3)]]]);
  });

  it("a resume edge is the parent only when the run's own link says resume; a pipeline edge never is", () => {
    const nodes = [
      node({ run_id: id(1) }),
      node({ run_id: id(2), link: "resume" }),
      node({ run_id: id(3) }),
      node({ run_id: id(4) }),
    ];
    const edges: TreeEdge[] = [
      { from: id(1), to: id(2), kind: "resume" },
      { from: id(1), to: id(3), kind: "resume" }, // a launcher resume: ordering only
      { from: id(1), to: id(4), kind: "pipeline_next" },
    ];
    const runs = nodes.map((n) => run({ run_id: n.run_id }));
    const sections = buildSections(withTree(runs, tree(nodes, edges)));
    expect(shape(sections.running)).toEqual([[id(1), [id(2)]], id(3), id(4)]);
    expect(sections.running[0]?.children[0]?.label).toBe("resumed");
  });

  it("an ended parent stays, dimmed, above its live child; an ended family with nothing live is left off", () => {
    const nodes = [
      node({ run_id: id(1), status: "ended", pill: "ended" }),
      node({ run_id: id(2), link: "subagent" }),
      node({ run_id: id(3), status: "ended", pill: "ended" }),
      node({ run_id: id(4), status: "ended", pill: "ended", link: "subagent" }),
    ];
    const edges: TreeEdge[] = [
      { from: id(1), to: id(2), kind: "subagent" },
      { from: id(3), to: id(4), kind: "subagent" },
    ];
    // the board lists the live child only (its ended parent is the tree's)
    const sections = buildSections(withTree([run({ run_id: id(2), link: "subagent" })], tree(nodes, edges)));
    expect(shape(sections.running)).toEqual([[id(1), [id(2)]]]);
    expect(sections.running[0]?.dimmed).toBe(true);
    expect(sections.running[0]?.live).toBe(false);
    expect(sections.running[0]?.children[0]?.dimmed).toBe(false);
    expect(sections.running[0]?.children[0]?.live).toBe(true);
  });

  it("a run whose parent the answer lacks is a root that says so", () => {
    const nodes = [node({ run_id: id(2), link: "subagent" })];
    const sections = buildSections(withTree([run({ run_id: id(2), link: "subagent" })], tree(nodes)));
    expect(sections.running[0]?.parentMissing).toBe(true);
    expect(sections.running[0]?.label).toBe("subagent");
  });

  it("a loop of family edges (never served, but guarded) never hangs or repeats a run", () => {
    const nodes = [node({ run_id: id(1) }), node({ run_id: id(2) })];
    const edges: TreeEdge[] = [
      { from: id(1), to: id(2), kind: "subagent" },
      { from: id(2), to: id(1), kind: "subagent" },
      { from: id(2), to: id(2), kind: "fork" },
    ];
    const runs = nodes.map((n) => run({ run_id: n.run_id }));
    const sections = buildSections(withTree(runs, tree(nodes, edges)));
    const all = flatten(sections.running, () => true).map((x) => x.id);
    expect(all.sort()).toEqual([id(1), id(2)]);
  });
});

describe("treeModel: pipelines", () => {
  const steps = [
    step(1, { step: "implementer" }),
    step(2, { step: "second-reviewer", verdict: "changes" }),
    step(3, { step: "fix-round", fix_round: 1 }),
    step(4, { step: "second-reviewer", fix_round: 1, state: "running" }),
  ];
  const pipeline: Pipeline = { pipeline_id: PIPE, root: id(1), steps };
  const nodes = steps.map((s, i) =>
    node({
      run_id: s.run_id as string,
      status: i === 3 ? "working" : "ended",
      pill: i === 3 ? "working" : "ended",
      pipeline_id: PIPE,
      step: s.step,
      fix_round: s.fix_round,
    }),
  );
  const edges: TreeEdge[] = [
    { from: id(1), to: id(2), kind: "pipeline_next" },
    { from: id(2), to: id(3), kind: "pipeline_next" },
    { from: id(1), to: id(3), kind: "resume" },
    { from: id(3), to: id(4), kind: "pipeline_next" },
  ];

  it("is one group headed by the implementer, the later steps under it in launch order, each named", () => {
    const sections = buildSections(withTree([run({ run_id: id(4) })], tree(nodes, edges, [pipeline])));
    expect(shape(sections.running)).toEqual([[id(1), [id(2), id(3), id(4)]]]);
    const head = sections.running[0] as TreeItem;
    expect(head.label).toBe("implementer");
    expect(head.children.map((c) => c.label)).toEqual([
      "second review",
      "fix round 1",
      "second review, round 1",
    ]);
    expect(head.children.map((c) => c.dimmed)).toEqual([true, true, false]);
  });

  it("a pipeline with no step running is under Recent pipelines, newest first", () => {
    const done = steps.map((s) => ({ ...s, state: "finished" as const }));
    const ended = nodes.map((n) => ({ ...n, status: "ended", pill: "ended" as const }));
    const other: Pipeline = {
      pipeline_id: "2b6b0000-0000-4000-8000-000000000002",
      root: id(9),
      steps: [step(9)],
    };
    const t = tree([...ended, node({ run_id: id(9), status: "ended", pill: "ended" })], edges, [
      other,
      { ...pipeline, steps: done },
    ]);
    const sections = buildSections(withTree([], t));
    expect(sections.running).toEqual([]);
    expect(sections.recent.map((x) => x.id)).toEqual([id(9), id(1)]);
  });

  it("a pruned implementer: the earliest kept step heads it; a step the store has no run for is left out", () => {
    const later = steps.slice(1).map((s, i) => (i === 0 ? { ...s, run_id: null } : s));
    const t = tree(nodes.slice(2), [], [{ pipeline_id: PIPE, root: null, steps: later }]);
    const sections = buildSections(withTree([run({ run_id: id(4) })], t));
    expect(shape(sections.running)).toEqual([[id(3), [id(4)]]]);
    expect(sections.running[0]?.label).toBe("fix round 1");
  });

  it("a step's own family hangs under it, before the next steps, ended or not", () => {
    const sub = node({ run_id: id(7), link: "subagent", since: "2026-11-20T09:00:00Z" });
    const done = node({ run_id: id(8), link: "subagent", status: "ended", pill: "ended" });
    const t = tree(
      [...nodes, sub, done],
      [...edges, { from: id(1), to: id(7), kind: "subagent" }, { from: id(7), to: id(8), kind: "subagent" }],
      [pipeline],
    );
    // the live subagent is on the board; its ended subagent is not, and stays because it is a step's family
    const sections = buildSections(
      withTree([run({ run_id: id(4) }), run({ run_id: id(7), link: "subagent" })], t),
    );
    expect(shape(sections.running)).toEqual([[id(1), [[id(7), [id(8)]], id(2), id(3), id(4)]]]);
  });

  it("an ended family outside any pipeline with nothing live stays off Running now", () => {
    const t = tree(
      [node({ run_id: id(20), status: "ended", pill: "ended" }), node({ run_id: id(21), link: "subagent" })],
      [{ from: id(20), to: id(21), kind: "subagent" }],
    );
    expect(buildSections(withTree([], t)).running).toEqual([]);
  });
});

describe("treeModel: Older and the cut", () => {
  it("nests an older run only under another older run, never dimmed against the others", () => {
    const o1 = run({ run_id: id(1), stale: true, status: "idle", pill: "idle" });
    const o2 = run({ run_id: id(2), stale: true, status: "idle", pill: "idle", link: "subagent" });
    const nodes = [node({ ...o1 }), node({ ...o2 }), node({ run_id: id(3) })];
    const edges: TreeEdge[] = [{ from: id(1), to: id(2), kind: "subagent" }];
    const sections = buildSections(withTree([run({ run_id: id(3) })], tree(nodes, edges), [o1, o2]));
    expect(shape(sections.older)).toEqual([[id(1), [id(2)]]]);
    expect(flatten(sections.older, () => true).every((x) => !x.dimmed)).toBe(true);
    expect(shape(sections.running)).toEqual([id(3)]);
  });

  it("passes on how many runs the server left out", () => {
    expect(buildSections(withTree([], tree([], [], [], 42))).leftOut).toBe(42);
  });
});

describe("treeModel: open by default and counting", () => {
  const leaf = (over: Partial<TreeItem> = {}): TreeItem => ({
    id: "x",
    run: { ...node({ run_id: "x" }) },
    label: null,
    dimmed: false,
    parentMissing: false,
    live: false,
    needsYou: false,
    children: [],
    ...over,
  });

  it("opens a family when a run under it is live or needs the user; counts every level", () => {
    const quiet = leaf({ children: [leaf({ id: "a" }), leaf({ id: "b", children: [leaf({ id: "c" })] })] });
    expect(openByDefault(quiet)).toBe(false);
    expect(descendants(quiet)).toBe(3);
    expect(openByDefault(leaf({ children: [leaf({ children: [leaf({ live: true })] })] }))).toBe(true);
    expect(openByDefault(leaf({ children: [leaf({ needsYou: true })] }))).toBe(true);
    expect(openByDefault(leaf({ live: true }))).toBe(false); // nothing under it
  });

  it("flattens depth first, skipping a closed family's runs", () => {
    const forest = [leaf({ id: "a", children: [leaf({ id: "b" })] }), leaf({ id: "c" })];
    expect(flatten(forest, () => true).map((x) => x.id)).toEqual(["a", "b", "c"]);
    expect(flatten(forest, () => false).map((x) => x.id)).toEqual(["a", "c"]);
  });
});

describe("treeModel: a step that is also a fork (review R5)", () => {
  it("keeps its step's name, not the link's", () => {
    const steps: PipelineStep[] = [step(1), step(2, { step: "fix-round", fix_round: 1, state: "running" })];
    const t = tree(
      [
        node({ run_id: id(1), pipeline_id: PIPE, step: "implementer" }),
        node({ run_id: id(2), link: "fork", pipeline_id: PIPE, step: "fix-round", fix_round: 1 }),
      ],
      [{ from: id(1), to: id(2), kind: "fork" }],
      [{ pipeline_id: PIPE, root: id(1), steps }],
    );
    const sections = buildSections(withTree([run({ run_id: id(2), link: "fork" })], t));
    expect(shape(sections.running)).toEqual([[id(1), [id(2)]]]);
    expect(sections.running[0]?.children[0]?.label).toBe("fix round 1");
  });
});
