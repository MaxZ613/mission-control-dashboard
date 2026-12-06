import { fireEvent, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { CLOSED_TOGGLE, liveBody, run } from "@/test/agents";
import { privateLeaks, renderWidget } from "../test-utils";
import def from "./index";
import { activeInside, finishedInside, type TreeItem } from "./treeModel";

/* s4-tree-busy: a closed family says how many runs inside it still work or wait for the user (the grid starts every
 * family closed, so these render the status board widget). */

const board = () => screen.getByRole("tree", { name: "Live agents" });
const topItem = () => within(board()).getAllByRole("treeitem")[0] as HTMLElement;
const idle = { status: "idle", pill: "idle" } as const;
const waits = { status: "waiting_input", pill: "waiting", waiting_for: "input" } as const;

beforeEach(() => {
  globalThis.localStorage.clear(); // the remembered open families
});

describe("run tree: what still works inside a closed family", () => {
  it("an idle parent with a working subagent keeps its own Idle pill and says 1 working inside", () => {
    const family = run({ run_id: "p", ...idle, children: [run({ run_id: "c", link: "subagent" })] });
    renderWidget(def, { state: "ok", data: liveBody([family]) });
    const top = topItem();
    expect(top).toHaveAttribute("aria-expanded", "false");
    expect(within(top).getByText("Idle")).toBeInTheDocument(); // not relabelled working
    expect(within(top).queryByText("Working")).not.toBeInTheDocument();
    expect(top).toHaveTextContent("1 working inside");
    // a label in words beside the pill, read in the row's name after the parent's own status
    expect(top).toHaveAccessibleName(/Idle\s*,\s*1 working inside/);
  });

  it("counts every level below (subagents of subagents), not just the direct children", () => {
    const family = run({
      run_id: "p",
      ...idle,
      children: [
        run({
          run_id: "c1",
          link: "subagent",
          ...idle,
          children: [run({ run_id: "g1", link: "subagent" }), run({ run_id: "g2", link: "subagent" })],
        }),
        run({ run_id: "c2", link: "subagent", ...idle }),
      ],
    });
    renderWidget(def, { state: "ok", data: liveBody([family]) });
    expect(topItem()).toHaveTextContent("2 working inside");
    expect(topItem()).toHaveTextContent("4 inside"); // the existing count is unchanged beside it
  });

  it("a descendant waiting for the user says needs you, first, with the working count after it", () => {
    const one = run({ run_id: "p", ...idle, children: [run({ run_id: "c", link: "subagent", ...waits })] });
    const first = renderWidget(def, { state: "ok", data: liveBody([one]) });
    expect(topItem()).toHaveTextContent("1 needs you inside");
    expect(topItem()).not.toHaveTextContent("working inside");
    first.unmount();
    const both = run({
      run_id: "p",
      ...idle,
      children: [
        run({ run_id: "c1", link: "subagent" }),
        run({ run_id: "c2", link: "subagent", children: [run({ run_id: "g", link: "fork", ...waits })] }),
      ],
    });
    const second = renderWidget(def, { state: "ok", data: liveBody([both]) });
    expect(topItem()).toHaveTextContent("1 needs you, 2 working inside");
    expect(topItem()).toHaveAccessibleName(/Idle\s*,\s*1 needs you,\s*2 working inside/);
    second.unmount();
    // review R2: two or more "need you"
    const two = run({
      run_id: "p",
      ...idle,
      children: [
        run({ run_id: "c1", link: "subagent", ...waits }),
        run({ run_id: "c2", link: "fork", ...waits }),
      ],
    });
    renderWidget(def, { state: "ok", data: liveBody([two]) });
    expect(topItem()).toHaveTextContent("2 need you inside");
  });

  it("an open family shows no label: its children show themselves", () => {
    const family = run({ run_id: "p", ...idle, children: [run({ run_id: "c", link: "subagent" })] });
    renderWidget(def, { state: "ok", data: liveBody([family]) });
    fireEvent.click(document.querySelector<HTMLElement>(CLOSED_TOGGLE) as HTMLElement);
    const top = topItem();
    expect(top).toHaveAttribute("aria-expanded", "true");
    expect(top).not.toHaveTextContent("working inside");
    expect(within(top).getAllByText("Working")).toHaveLength(1); // the child's own pill
  });

  it("nothing active inside (idle, ended, failed), or no family at all: no working label", () => {
    const family = run({
      run_id: "p",
      children: [
        run({ run_id: "c1", link: "subagent", ...idle }),
        run({ run_id: "c2", link: "subagent", status: "ended", pill: "ended" }),
        run({ run_id: "c3", link: "subagent", status: "ended", pill: "failed" }),
      ],
    });
    renderWidget(def, { state: "ok", data: liveBody([family, run({ run_id: "solo" })]) });
    const [top, solo] = within(board()).getAllByRole("treeitem") as [HTMLElement, HTMLElement];
    expect(top).toHaveTextContent("3 inside");
    expect(top).not.toHaveTextContent(/working inside|needs you/);
    // CS: the pill, then only the finished tag (the idle and the ended run; the failed one is not "finished")
    expect(top).toHaveAccessibleName(/Working\s*,\s*2 finished inside\s*1m/);
    expect(solo).not.toHaveTextContent("inside");
  });

  it("at privacy semi and full: the counts show, no name does", () => {
    const secret = "Orion-Secret-Project";
    const family = run({
      run_id: "p",
      ...idle,
      project: secret,
      children: [run({ run_id: "c", link: "subagent", project: secret, ...waits })],
    });
    for (const level of ["semi", "full"] as const) {
      const harness = renderWidget(def, { state: "ok", data: liveBody([family]) }, level);
      expect(topItem()).toHaveTextContent("1 needs you inside");
      expect(privateLeaks([secret])).toEqual([]);
      harness.unmount();
    }
  });

  it("activeInside: counts working and waiting at every level, and nothing else", () => {
    const leaf = (pill: TreeItem["run"]["pill"], children: TreeItem[] = []): TreeItem => ({
      id: pill,
      run: run({ pill }),
      label: null,
      dimmed: false,
      parentMissing: false,
      live: true,
      needsYou: false,
      children,
    });
    expect(activeInside(leaf("working"))).toEqual({ working: 0, waiting: 0 }); // its own status is not "inside"
    const nested = leaf("idle", [
      leaf("failed", [leaf("waiting", [leaf("working")])]),
      leaf("ended"),
      leaf("working"),
    ]);
    expect(activeInside(nested)).toEqual({ working: 2, waiting: 1 });
  });
});

/* CS (stage 5.1): a closed family says how many runs inside it have finished, next to the "working inside" tag (side
 * sessions with a live parent are no longer listed under Your turn). */
describe("run tree: what has finished inside a closed family", () => {
  const side = (id: string, extra: Partial<Parameters<typeof run>[0]> = {}) =>
    run({ run_id: id, link: "side-session", ...idle, ...extra });

  it("a closed family with finished side sessions says N finished inside, in the row's name", () => {
    const family = run({
      run_id: "p",
      children: [side("s1"), side("s2"), run({ run_id: "c", link: "subagent" })],
    });
    renderWidget(def, { state: "ok", data: liveBody([family]) });
    const top = topItem();
    expect(top).toHaveAttribute("aria-expanded", "false");
    expect(top).toHaveTextContent("1 working inside");
    expect(top).toHaveTextContent("2 finished inside");
    // words, not colour only: read after the working tag, in the row's accessible name
    expect(top).toHaveAccessibleName(/Working\s*,\s*1 working inside\s*,\s*2 finished inside/);
  });

  it("an open family shows no finished label: its children show themselves", () => {
    const family = run({ run_id: "p", children: [side("s1")] });
    renderWidget(def, { state: "ok", data: liveBody([family]) });
    expect(topItem()).toHaveTextContent("1 finished inside");
    fireEvent.click(document.querySelector<HTMLElement>(CLOSED_TOGGLE) as HTMLElement);
    expect(topItem()).toHaveAttribute("aria-expanded", "true");
    expect(topItem()).not.toHaveTextContent("finished inside");
    expect(within(topItem()).getAllByText("Idle")).toHaveLength(1); // the child's own pill
  });

  it("nothing finished inside (working, waiting, failed): no finished label", () => {
    const family = run({
      run_id: "p",
      ...idle,
      children: [
        run({ run_id: "c1", link: "subagent" }),
        side("s1", waits),
        side("s2", { status: "ended", pill: "failed" }),
      ],
    });
    renderWidget(def, { state: "ok", data: liveBody([family]) });
    expect(topItem()).toHaveTextContent("3 inside");
    expect(topItem()).not.toHaveTextContent("finished inside");
  });

  it("at privacy semi and full: the count shows, no name does", () => {
    const secret = "Orion-Secret-Project";
    const family = run({ run_id: "p", project: secret, children: [side("s1", { project: secret })] });
    for (const level of ["semi", "full"] as const) {
      const harness = renderWidget(def, { state: "ok", data: liveBody([family]) }, level);
      expect(topItem()).toHaveTextContent("1 finished inside");
      expect(privateLeaks([secret])).toEqual([]);
      harness.unmount();
    }
  });

  it("finishedInside: counts idle and ended runs at every level, and nothing else", () => {
    const leaf = (pill: TreeItem["run"]["pill"], children: TreeItem[] = []): TreeItem => ({
      id: pill,
      run: run({ pill }),
      label: null,
      dimmed: false,
      parentMissing: false,
      live: true,
      needsYou: false,
      children,
    });
    expect(finishedInside(leaf("idle"))).toBe(0); // its own status is not "inside"
    const nested = leaf("working", [
      leaf("failed", [leaf("idle", [leaf("ended")])]),
      leaf("waiting"),
      leaf("working", [leaf("idle")]),
    ]);
    expect(finishedInside(nested)).toBe(3);
  });
});
