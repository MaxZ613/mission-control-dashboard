import { screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { agentsLiveSchema } from "@/api/agents";
import { liveBody, run } from "@/test/agents";
import { renderWidget } from "../test-utils";
import { backgroundCount } from "./AgentsStatus";
import { BACKGROUND_PILLS } from "./common";
import def from "./index";
import { buildSections } from "./treeModel";

/* 5.2 BG (docs/briefs/s5-2-background-work.md): an idle run whose background work still runs says so on the Running
 * card: "Waiting on tests" with a dashed blue ring, "Idle · background" with a lighter one, and a hover title. */

const board = () => screen.getByRole("tree", { name: "Live agents" });
const item = (runId: string) =>
  within(board())
    .getAllByRole("treeitem")
    .find((el) => el.getAttribute("data-run-item") === runId) as HTMLElement;
/** The run's own status pill (its row's, never a child's). */
const pillOf = (runId: string) => {
  const row = item(runId).firstElementChild as HTMLElement;
  return row.querySelector("[data-tone]") as HTMLElement;
};
const idle = { status: "idle", pill: "idle" } as const;

beforeEach(() => {
  globalThis.localStorage.clear();
});

describe("the Running card's pill for background work", () => {
  it("says tests running, with the dashed blue ring and its title, for an idle run with a test run open", () => {
    renderWidget(def, { state: "ok", data: liveBody([run({ run_id: "a", ...idle, background: "tests" })]) });
    const pill = pillOf("a");
    expect(pill).toHaveTextContent("Waiting on tests");
    expect(pill).toHaveAttribute("title", "A background test run is still going");
    expect(pill).toHaveAttribute("data-background", "tests");
    expect(pill.className).toMatch(/bgTests/);
    expect(pill.className).not.toMatch(/bgOther/);
    expect(pill).toHaveAttribute("data-tone", "muted"); // still the idle dot
  });

  it("says background, with the lighter ring and its title, for any other background work", () => {
    renderWidget(def, { state: "ok", data: liveBody([run({ run_id: "b", ...idle, background: "other" })]) });
    const pill = pillOf("b");
    expect(pill).toHaveTextContent("Idle · background");
    expect(pill).toHaveAttribute("title", "Background work is still going");
    expect(pill.className).toMatch(/bgOther/);
    expect(pill.className).not.toMatch(/bgTests/);
  });

  it("is the plain Idle pill with no background, from an older server, or when the run is stale", () => {
    const runs = [
      run({ run_id: "c", ...idle, background: null }),
      run({ run_id: "d", ...idle }), // an older server: no field
      run({
        run_id: "e",
        ...idle,
        stale: true,
        background: "tests",
        children: [run({ run_id: "e1", link: "subagent" })],
      }),
    ];
    renderWidget(def, { state: "ok", data: liveBody(runs) });
    for (const id of ["c", "d", "e"]) {
      const pill = pillOf(id);
      expect(pill.textContent).toBe("Idle");
      expect(pill).not.toHaveAttribute("title");
      expect(pill).not.toHaveAttribute("data-background");
      expect(pill.className).not.toMatch(/bg(Tests|Other)/);
    }
  });

  // 5.2 FE (docs/briefs/s5-2-family-eta.md): a waiting run adds its background to its own words; a working run keeps
  // its words and shows only the ring
  it("rings a working run without new words, and a waiting run adds the background to its own words", () => {
    const runs = [
      run({ run_id: "w", background: "tests" }),
      run({
        run_id: "x",
        status: "waiting_input",
        pill: "waiting",
        waiting_for: "input",
        background: "other",
      }),
    ];
    renderWidget(def, { state: "ok", data: liveBody(runs) });
    expect(pillOf("w").textContent).toBe("Working");
    expect(pillOf("x").textContent).toBe("Waiting for you · background");
    expect(pillOf("w")).toHaveAttribute("data-background", "tests");
    expect(pillOf("x")).toHaveAttribute("data-background", "other");
  });

  it("shows a subagent waiting on its own test run under its parent, and the parent's pill stays its own", () => {
    const family = run({
      run_id: "p",
      ...idle,
      children: [run({ run_id: "s", link: "subagent", ...idle, background: "tests" })],
    });
    renderWidget(def, { state: "ok", data: liveBody([family]) });
    expect(pillOf("p").textContent).toBe("Idle");
    expect(item("p")).toHaveTextContent("1 inside"); // the subagent is counted inside, not gone
  });

  it("puts the background work in the Idle count's words, as a part of it", () => {
    const runs = [
      run({ run_id: "a", ...idle, background: "tests" }),
      run({ run_id: "b", ...idle }),
      run({ run_id: "w" }),
    ];
    renderWidget(def, { state: "ok", data: liveBody(runs) });
    const counts = document.querySelector('[aria-label="Live agents by status"]') as HTMLElement;
    expect(counts).toHaveTextContent("Idle2 (1 background)");
    expect(counts).toHaveTextContent("Working1");
  });

  it("leaves the Idle count alone when nothing runs in the background", () => {
    renderWidget(def, { state: "ok", data: liveBody([run({ run_id: "b", ...idle })]) });
    expect(
      document.querySelector('[aria-label="Live agents by status"]') as HTMLElement,
    ).not.toHaveTextContent("background");
  });
});

describe("background work in the data layer", () => {
  it("counts only the idle runs that are not stale, at every level", () => {
    const live = liveBody([
      run({
        run_id: "p",
        ...idle,
        background: "other",
        children: [
          run({ run_id: "s1", link: "subagent", ...idle, background: "tests" }),
          run({ run_id: "s2", link: "subagent", background: "tests" }), // working: never counted
        ],
      }),
      run({ run_id: "q", ...idle, stale: true, background: "tests", children: [run({ run_id: "q1" })] }),
    ]);
    expect(backgroundCount(buildSections(live).running)).toBe(2);
  });

  it("parses a served value, and turns an unknown or missing one into none", () => {
    const body = liveBody([
      run({ run_id: "a", ...idle, background: "tests" }),
      run({ run_id: "b", ...idle, background: "pytest -q" as never }),
      run({ run_id: "c", ...idle }),
    ]);
    const parsed = agentsLiveSchema.parse(body);
    expect(parsed.groups.map((g) => g.runs[0]?.background ?? null)).toEqual(["tests", null, null]);
    expect(parsed.groups[1]?.runs[0]?.background).toBeNull(); // an unknown label is caught, never shown
  });

  it("has words, a title and a ring for each served label", () => {
    expect(Object.keys(BACKGROUND_PILLS).sort()).toEqual(["other", "tests"]);
    expect(BACKGROUND_PILLS.tests.text).toBe("Waiting on tests");
    expect(BACKGROUND_PILLS.other.text).toBe("Idle · background");
  });
});
