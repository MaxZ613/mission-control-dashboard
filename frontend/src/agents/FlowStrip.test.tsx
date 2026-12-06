import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Pipeline, PipelineStep, RunDetail, TreeNode } from "@/api/agents";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import {
  agentsHandlers,
  DETAIL_RUN_ID,
  launchesBody,
  launchItem,
  liveBody,
  run,
  runDetailBody,
  runDetailHandler,
  treeNode,
} from "@/test/agents";
import { server } from "@/test/server";
import { AgentsPage } from "./AgentsPage";
import { findPipeline, FlowStripView, ghostNext } from "./FlowStrip";

/* B6b: the pipeline flow strip in Run details. */

const PIPE = "2b6b0000-0000-4000-8000-000000000001";
const RUN = (n: number) => `0b6b0000-0000-4000-8000-${n.toString(16).padStart(12, "0")}`;
const LAUNCH = (n: number) => `1b6b0000-0000-4000-8000-${n.toString(16).padStart(12, "0")}`;

function step(n: number, overrides: Partial<PipelineStep> = {}): PipelineStep {
  return {
    checks_passed: null,
    launch_id: LAUNCH(n),
    run_id: RUN(n),
    step: "implementer",
    fix_round: 0,
    verdict: null,
    state: "finished",
    launched_at: null,
    ended_at: null,
    seconds: 1200,
    ...overrides,
  };
}

const pipeline: Pipeline = {
  pipeline_id: PIPE,
  root: RUN(1),
  steps: [
    step(1),
    step(2, { step: "second-reviewer", verdict: "changes", seconds: 300 }),
    step(3, { step: "fix-round", fix_round: 1, run_id: null }),
    step(4, { step: "second-reviewer", fix_round: 1, state: "running", seconds: 40 }),
  ],
};

describe("FlowStrip: the pure parts", () => {
  it("finds the run's pipeline by its step, else by the launch's pipeline id", () => {
    const other: Pipeline = { pipeline_id: "2b6b0000-0000-4000-8000-000000000002", root: null, steps: [] };
    expect(findPipeline([other, pipeline], RUN(2), null)).toBe(pipeline);
    expect(findPipeline([other, pipeline], "elsewhere", PIPE)).toBe(pipeline);
    expect(findPipeline([other, pipeline], "elsewhere", null)).toBeUndefined();
    expect(findPipeline([other, pipeline], "elsewhere", undefined)).toBeUndefined();
  });

  it("the ghost is the launcher's next step after the pipeline's last step, never another launch's", () => {
    const next = { template_id: "fix-round" as const, parent_launch: LAUNCH(4) };
    expect(ghostNext(pipeline, [{ launch_id: LAUNCH(4), next }])).toEqual(next);
    expect(ghostNext(pipeline, [{ launch_id: LAUNCH(2), next }])).toBeNull();
    expect(ghostNext(pipeline, undefined)).toBeNull();
    expect(ghostNext({ ...pipeline, steps: [] }, [{ launch_id: LAUNCH(4), next }])).toBeNull();
  });
});

describe("FlowStrip: the strip", () => {
  it("shows the steps left to right with state, duration and the verdict as the agent's claim; marks the open run", () => {
    render(<FlowStripView pipeline={pipeline} runId={RUN(4)} next={null} onOpen={vi.fn()} />);
    const strip = screen.getByRole("region", { name: "Pipeline steps, left to right" });
    const items = within(strip).getAllByRole("listitem");
    expect(items.map((li) => li.querySelector("[class*=name]")?.textContent)).toEqual([
      "implementer",
      "second review",
      "fix round 1",
      "second review, round 1",
    ]);
    expect(items[0]).toHaveTextContent("Finished");
    expect(items[0]).toHaveTextContent("20m");
    expect(items[1]).toHaveTextContent("verdict: changes (the agent's claim)");
    expect(items[3]).toHaveTextContent("Running");
    expect(items[3]).toHaveAttribute("aria-current", "step");
    expect(items.filter((li) => li.hasAttribute("aria-current"))).toHaveLength(1);
    // the arrows are decoration: three between four steps, hidden from assistive tech
    expect(strip.querySelectorAll('[aria-hidden="true"]')).toHaveLength(3);
  });

  it("a known step opens its run; the open run and a step with no run are not buttons", async () => {
    const user = userEvent.setup();
    const onOpen = vi.fn();
    render(<FlowStripView pipeline={pipeline} runId={RUN(4)} next={null} onOpen={onOpen} />);
    const buttons = screen.getAllByRole("button");
    expect(buttons).toHaveLength(2); // implementer, first review
    await user.click(buttons[1] as HTMLElement);
    expect(onOpen).toHaveBeenCalledWith(RUN(2), buttons[1]);
    const unknown = screen.getByText("fix round 1").closest("[aria-disabled]");
    expect(unknown).toHaveAttribute("aria-disabled", "true");
  });

  it("shows the next step as a ghost at the end (display only)", () => {
    render(
      <FlowStripView
        pipeline={pipeline}
        runId={RUN(4)}
        next={{ template_id: "stage-end-checks", parent_launch: LAUNCH(4) }}
        onOpen={vi.fn()}
      />,
    );
    const ghost = screen.getByText("Stage-end checks").closest("li") as HTMLElement;
    expect(ghost).toHaveAttribute("data-flow-ghost", "stage-end-checks");
    expect(ghost).toHaveTextContent("Next, not started");
    expect(within(ghost).queryByRole("button")).not.toBeInTheDocument();
  });
});

describe("FlowStrip: while the live answer catches up", () => {
  it("shows the board's loading-more hint only while partial", () => {
    const { rerender } = render(
      <FlowStripView pipeline={pipeline} runId={RUN(4)} next={null} onOpen={vi.fn()} partial />,
    );
    expect(screen.getByText("still loading: steps can still appear")).toBeInTheDocument();
    rerender(<FlowStripView pipeline={pipeline} runId={RUN(4)} next={null} onOpen={vi.fn()} />);
    expect(screen.queryByText(/still loading/)).not.toBeInTheDocument();
  });
});

describe("FlowStrip: in Run details", () => {
  let seen: string[];
  const MAIN = DETAIL_RUN_ID;
  const steps: Pipeline = {
    pipeline_id: PIPE,
    root: RUN(1),
    steps: [
      step(1),
      step(5, { run_id: MAIN, step: "second-reviewer", state: "running", launch_id: LAUNCH(5) }),
    ],
  };
  const stepNode = (runId: string, extra: Partial<TreeNode> = {}): TreeNode =>
    treeNode({ run_id: runId, pipeline_id: PIPE, fix_round: 0, ...extra });

  function answer(id: string): RunDetail | null {
    if (id === MAIN || id === RUN(1)) return runDetailBody({ run: { run_id: id, desktop_id: null } });
    return null;
  }

  beforeEach(() => {
    resetStores();
    mockApi();
    globalThis.localStorage.clear();
    seen = [];
    const live = {
      ...liveBody([run({ run_id: MAIN })]),
      tree: {
        nodes: [
          stepNode(RUN(1), { status: "ended", pill: "ended", step: "implementer" }),
          stepNode(MAIN, { step: "second-reviewer" }),
        ],
        edges: [{ from: RUN(1), to: MAIN, kind: "pipeline_next" as const }],
        pipelines: [steps],
        cut: { left_out: 0, cycles: 0 },
      },
    };
    server.use(
      ...agentsHandlers({
        live,
        launches: launchesBody({
          launches: [
            launchItem({
              launch_id: LAUNCH(5),
              run_id: MAIN,
              pipeline_id: PIPE,
              next: { template_id: "fix-round", parent_launch: LAUNCH(5) },
            }),
          ],
        }),
      }),
      runDetailHandler(answer, seen),
    );
  });

  it("a pipeline step's details show the strip with the ghost next step; a step opens its run", async () => {
    const user = userEvent.setup();
    renderApp(<AgentsPage />);
    const tree = await screen.findByRole("tree", { name: "Live agents" });
    const head = within(tree).getAllByRole("treeitem")[0] as HTMLElement;
    expect(head).toHaveTextContent("implementer");
    const main = within(tree)
      .getAllByRole("treeitem")
      .find((li) => li.getAttribute("data-run-item") === MAIN) as HTMLElement;
    await user.click(within(main).getByRole("button", { name: "Run details" }));
    const panel = await screen.findByRole("region", { name: "Run details" });
    const strip = await within(panel).findByRole("region", { name: "Pipeline steps, left to right" });
    expect(await within(strip).findByText("Fix round")).toBeInTheDocument();
    await user.click(within(strip).getByRole("button"));
    await waitFor(() => {
      expect(seen.at(-1)).toBe(`/api/agents/run?id=${RUN(1)}&privacy=off`);
    });
  });
});
