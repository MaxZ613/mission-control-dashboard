import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import { useAlertHighlight } from "@/alerts/highlight";
import { agentsLiveSchema, type Eta, type Family } from "@/api/agents";
import { liveBody, run } from "@/test/agents";
import { renderWidget, TEST_NOW } from "../test-utils";
import { AgentPill } from "./common";
import def from "./index";
import { finishedInside, finishedItems } from "./treeModel";

/* 5.2 SY (docs/briefs/s5-2-side-session-turn.md): a session whose turn ended with the "done" label is served off the
 * board in `finished`, with the pill "done". Running now shows them behind one "N finished" fold (closed at first); each
 * row says Done (muted, like Ended), keeps its background work's words and ring and its helpers' line. An older server
 * (no `finished`) and a malformed list show nothing. The clock is pinned (TEST_NOW). */

const MIN = 60_000;
const at = (ms: number) => new Date(TEST_NOW + ms).toISOString();
const ESTIMATE: Eta = { started: at(-28 * MIN), usual_s: 2400, range_s: null, runs: 8 };
const FAMILY: Family = {
  helpers: 1,
  helpers_working: 1,
  tests_open: 0,
  next_due: null,
  next_range: null,
  over: false,
};
const done = { status: "idle", pill: "done" } as const;

beforeEach(() => {
  globalThis.localStorage.clear();
});

function pill(background: "tests" | "other" | null, eta?: Eta | null) {
  const { container } = render(<AgentPill pill="done" background={background} eta={eta} now={TEST_NOW} />);
  return container.querySelector("[data-tone]") as HTMLElement;
}

describe("the Done pill", () => {
  it("says Done, muted like Ended", () => {
    const p = pill(null);
    expect(p.textContent).toBe("Done");
    expect(p).toHaveAttribute("data-tone", "muted");
    expect(p).not.toHaveAttribute("data-background");
  });

  it("keeps its open background work's words, ring and estimate, even where the caller asks for no busy rows", () => {
    const tests = pill("tests", ESTIMATE);
    expect(tests.textContent).toBe("Done · tests running · ~12 min left");
    expect(tests).toHaveAttribute("data-background", "tests");
    expect(tests).toHaveAttribute("data-ring", "progress");
    expect(tests.getAttribute("title")?.split("\n").slice(0, 2)).toEqual([
      "Status: Done",
      "Background: A background test run is still going",
    ]);
    expect(pill("other").textContent).toBe("Done · background");
  });
});

const fold = () => screen.queryByRole("button", { name: /finished$/ });

describe("the Finished fold on Running now", () => {
  it("is absent with no done session, from an older server, and with a malformed list", () => {
    renderWidget(def, { state: "ok", data: liveBody([run({ run_id: "w" })]) });
    expect(fold()).toBeNull();
    const older = liveBody([run({ run_id: "w" })]) as Record<string, unknown>;
    delete older["finished"];
    delete older["finished_total"];
    const parsed = agentsLiveSchema.parse(older);
    expect([parsed.finished, parsed.finished_total]).toEqual([[], 0]);
    const broken = agentsLiveSchema.parse({ ...older, finished: [{ run_id: 3 }], finished_total: "x" });
    expect([broken.finished, broken.finished_total]).toEqual([[], 0]);
  });

  it("parses the done pill wherever a run is served, and refuses an unknown one", () => {
    const body = liveBody([
      run({ run_id: "p", children: [run({ run_id: "s", link: "side-session", ...done })] }),
    ]);
    expect(agentsLiveSchema.parse(body).groups[0]?.runs[0]?.children[0]?.pill).toBe("done");
    const bad = liveBody([run({ run_id: "p", pill: "finished" as never })]);
    expect(agentsLiveSchema.safeParse(bad).success).toBe(false);
  });

  it("holds the done sessions behind one line, closed at first, out of the counts and the live tree", async () => {
    const finished = [
      run({ run_id: "d1", link: "side-session", ...done, background: "tests", eta: ESTIMATE }),
      run({ run_id: "d2", ...done, family: FAMILY }),
    ];
    const body = liveBody([run({ run_id: "w" })], { finished, finished_total: 2 });
    renderWidget(def, { state: "ok", data: body });
    const live = screen.getByRole("tree", { name: "Live agents" });
    expect(
      within(live)
        .getAllByRole("treeitem")
        .map((el) => el.getAttribute("data-run-item")),
    ).toEqual(["w"]);
    const toggle = fold() as HTMLElement;
    expect(toggle).toHaveTextContent("2 finished");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("tree", { name: "Finished agents" })).toBeNull();
    await userEvent.click(toggle);
    const list = screen.getByRole("tree", { name: "Finished agents" });
    const rows = within(list).getAllByRole("treeitem");
    expect(rows.map((el) => el.getAttribute("data-run-item"))).toEqual(["d1", "d2"]);
    const pillOf = (el: HTMLElement) => el.firstElementChild?.querySelector("[data-tone]") as HTMLElement;
    expect(pillOf(rows[0] as HTMLElement).textContent).toBe("Done · tests running · ~12 min left");
    expect(rows[0]).toHaveTextContent("side session ·");
    expect(pillOf(rows[1] as HTMLElement).textContent).toBe("Done");
    expect(rows[1]?.querySelector("[data-family]")?.textContent).toBe(", Waiting on 1 helper");
  });

  it("opens itself while an alert's highlight names a run inside, and only then", () => {
    const finished = [run({ run_id: "d1", ...done })];
    useAlertHighlight.setState({ runIds: ["someone-else"] });
    const { unmount } = renderWidget(def, {
      state: "ok",
      data: liveBody([], { finished, finished_total: 1 }),
    });
    expect(fold()).toHaveAttribute("aria-expanded", "false");
    unmount();
    useAlertHighlight.setState({ runIds: ["d1"] });
    renderWidget(def, { state: "ok", data: liveBody([], { finished, finished_total: 1 }) });
    expect(fold()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("tree", { name: "Finished agents" })).toBeInTheDocument();
    useAlertHighlight.setState({ runIds: [] });
  });

  it("says how many more the server did not list", async () => {
    const finished = [run({ run_id: "d1", ...done })];
    renderWidget(def, { state: "ok", data: liveBody([], { finished, finished_total: 101 }) });
    await userEvent.click(fold() as HTMLElement);
    expect(screen.getByText("and 100 more")).toBeInTheDocument();
  });
});

describe("the tree model", () => {
  it("turns the served rows into flat items with their link label", () => {
    const items = finishedItems({ finished: [run({ run_id: "d", link: "side-session", ...done })] });
    expect(items.map((i) => [i.id, i.label, i.dimmed, i.needsYou, i.children.length])).toEqual([
      ["d", "side session", false, false, 0],
    ]);
  });

  it("counts a done run under a closed family as finished inside", () => {
    const [item] = finishedItems({
      finished: [run({ run_id: "p", children: [run({ run_id: "c", ...done }), run({ run_id: "w" })] })],
    });
    expect(finishedInside(item as never)).toBe(1);
  });
});
