import { render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { agentsLiveSchema, type Eta, type Family } from "@/api/agents";
import { clockTime } from "@/lib/format";
import { liveBody, run } from "@/test/agents";
import { renderWidget, TEST_NOW } from "../test-utils";
import { AgentPill, familyTitle, familyWords, type PillKind } from "./common";
import def from "./index";

/* 5.2 FE (docs/briefs/s5-2-family-eta.md): an idle session whose helpers still work says so beside its pill ("Waiting
 * on 3 helpers · next result in ~8 min (5–20)", "· overdue"), and a row that is not idle shows its own background work:
 * Waiting for you keeps its words and adds the background as a quieter second part, Working keeps its words and shows
 * the ring only, Ended and Failed show none. The clock is pinned (TEST_NOW) everywhere. */

const MIN = 60_000;
const at = (ms: number) => new Date(TEST_NOW + ms).toISOString();
const FAMILY: Family = {
  helpers: 3,
  helpers_working: 1,
  tests_open: 2,
  next_due: at(8 * MIN),
  next_range: [at(5 * MIN), at(20 * MIN)],
  over: false,
};
const ESTIMATE: Eta = { started: at(-28 * MIN), usual_s: 2400, range_s: null, runs: 8 };
const OVER: Eta = { started: at(-50 * MIN), usual_s: 2400, range_s: null, runs: 8 };
const idle = { status: "idle", pill: "idle" } as const;
const waiting = { status: "waiting_input", pill: "waiting", waiting_for: "input needed" } as const;

const board = () => screen.getByRole("tree", { name: "Live agents" });
const item = (runId: string) =>
  within(board())
    .getAllByRole("treeitem")
    .find((el) => el.getAttribute("data-run-item") === runId) as HTMLElement;
/** The run's own row (never a child's). */
const rowOf = (runId: string) => item(runId).firstElementChild as HTMLElement;
const pillOf = (runId: string) => rowOf(runId).querySelector("[data-tone]") as HTMLElement;
const familyOf = (runId: string) => rowOf(runId).querySelector("[data-family]");
const clock = (ms: number) =>
  clockTime(Math.round(ms / 1000), new Date(ms).toDateString() !== new Date(TEST_NOW).toDateString());

beforeEach(() => {
  globalThis.localStorage.clear();
});

describe("the family line's words", () => {
  it("says the helpers and when the next result is due, with the soonest range", () => {
    expect(familyWords(FAMILY, TEST_NOW)).toBe("Waiting on 3 helpers · next result in ~8 min (5–20)");
    expect(familyWords({ ...FAMILY, next_range: [at(8 * MIN), at(8 * MIN + 20_000)] }, TEST_NOW)).toBe(
      "Waiting on 3 helpers · next result in ~8 min",
    ); // the same minutes at both ends: no range
    expect(familyWords({ ...FAMILY, next_range: null }, TEST_NOW)).toBe(
      "Waiting on 3 helpers · next result in ~8 min",
    );
  });

  it("says 'up to' once the soonest low end has passed, and never 0 min", () => {
    expect(familyWords({ ...FAMILY, next_range: [at(-MIN), at(20 * MIN)] }, TEST_NOW)).toBe(
      "Waiting on 3 helpers · next result in ~8 min (up to 20)",
    );
    expect(familyWords({ ...FAMILY, next_due: at(-30_000), next_range: null }, TEST_NOW)).toBe(
      "Waiting on 3 helpers · next result in ~1 min",
    );
    expect(familyWords({ ...FAMILY, next_due: at(89_000), next_range: null }, TEST_NOW)).toContain("~1 min");
    // past the soonest usual time, inside its range: "up to", never a "~1 min" that stays until the high end
    expect(
      familyWords({ ...FAMILY, next_due: at(-2 * MIN), next_range: [at(-5 * MIN), at(10 * MIN)] }, TEST_NOW),
    ).toBe("Waiting on 3 helpers · next result in up to 10 min");
    expect(
      familyWords({ ...FAMILY, next_due: at(0), next_range: [at(-5 * MIN), at(10 * MIN)] }, TEST_NOW),
    ).toBe("Waiting on 3 helpers · next result in up to 10 min");
    expect(familyWords({ ...FAMILY, next_due: at(90_000), next_range: null }, TEST_NOW)).toContain("~2 min");
  });

  it("says overdue, tests running without an estimate, or the helpers alone", () => {
    const one = {
      ...FAMILY,
      helpers: 1,
      helpers_working: 0,
      tests_open: 1,
      next_due: null,
      next_range: null,
    };
    expect(familyWords({ ...one, over: true }, TEST_NOW)).toBe("Waiting on 1 helper · overdue");
    expect(familyWords(one, TEST_NOW)).toBe("Waiting on 1 helper · tests running");
    expect(familyWords({ ...one, helpers: 2, tests_open: 0 }, TEST_NOW)).toBe("Waiting on 2 helpers");
    expect(familyWords({ ...FAMILY, next_due: "soon", next_range: null }, TEST_NOW)).toBe(
      "Waiting on 3 helpers",
    );
    expect(familyWords({ ...FAMILY, next_range: ["soon", "later"] }, TEST_NOW)).toBe(
      "Waiting on 3 helpers · next result in ~8 min",
    );
  });

  it("has a hover title with the counts in full and the clock times", () => {
    expect(familyTitle(FAMILY, TEST_NOW).split("\n")).toEqual([
      "3 helpers are working or running background work: 1 working, 2 test runs open",
      `Next result due around ${clock(TEST_NOW + 8 * MIN)} (between ${clock(TEST_NOW + 5 * MIN)} and ${clock(TEST_NOW + 20 * MIN)})`,
    ]);
    const one = { ...FAMILY, helpers: 1, tests_open: 1, next_range: null };
    expect(familyTitle(one, TEST_NOW).split("\n")).toEqual([
      "1 helper is working or running background work: 1 working, 1 test run open",
      `Next result due around ${clock(TEST_NOW + 8 * MIN)}`,
    ]);
    expect(
      familyTitle({ ...FAMILY, next_due: null, next_range: null, over: true }, TEST_NOW).split("\n")[1],
    ).toBe("Every open test run is past its usual time");
    expect(familyTitle({ ...FAMILY, next_due: null, next_range: null }, TEST_NOW).split("\n")).toHaveLength(
      1,
    );
  });
});

describe("the family line on the Running card", () => {
  it("shows beside an idle session's pill, which keeps its own words", () => {
    const session = run({
      run_id: "p",
      ...idle,
      family: FAMILY,
      children: [run({ run_id: "s", link: "subagent", ...idle, background: "tests", eta: ESTIMATE })],
    });
    renderWidget(def, { state: "ok", data: liveBody([session]) });
    expect(pillOf("p").textContent).toBe("Idle");
    const line = familyOf("p") as HTMLElement;
    expect(line.textContent).toBe(", Waiting on 3 helpers · next result in ~8 min (5–20)");
    expect(line).toHaveAttribute("title", familyTitle(FAMILY, TEST_NOW));
    expect(item("p")).toHaveAccessibleName(/Idle,\s?Waiting on 3 helpers · next result in ~8 min/);
  });

  it("says overdue when every open test run is past its high end", () => {
    const over = { ...FAMILY, next_due: null, next_range: null, over: true };
    renderWidget(def, { state: "ok", data: liveBody([run({ run_id: "p", ...idle, family: over })]) });
    expect(familyOf("p")?.textContent).toBe(", Waiting on 3 helpers · overdue");
  });

  it("shows nothing when null, absent (an older server), stale, or on a row that is not idle", () => {
    const runs = [
      run({ run_id: "a", ...idle, family: null }),
      run({ run_id: "b", ...idle }),
      run({ run_id: "c", ...idle, stale: true, family: FAMILY, children: [run({ run_id: "c1" })] }),
      run({ run_id: "d", family: FAMILY }), // working
      run({ run_id: "e", ...waiting, family: FAMILY }),
    ];
    renderWidget(def, { state: "ok", data: liveBody(runs) });
    for (const id of ["a", "b", "c", "d", "e"]) expect(familyOf(id)).toBeNull();
  });
});

/** A pill alone, at TEST_NOW. */
function pill(kind: PillKind, background: "tests" | "other" | null, eta?: Eta | null, label?: string) {
  const { container } = render(
    <AgentPill
      pill={kind}
      background={background}
      eta={eta}
      now={TEST_NOW}
      busy
      {...(label === undefined ? {} : { label })}
    />,
  );
  return container.querySelector("[data-tone]") as HTMLElement;
}

describe("the background of a row that is not idle", () => {
  it("adds the background to Waiting for you as a quieter second part, with the same ETA and ring", () => {
    const tests = pill("waiting", "tests", ESTIMATE);
    expect(tests.textContent).toBe("Waiting for you · tests running · ~12 min left");
    expect(tests.querySelector("[data-background-words]")?.textContent).toBe(
      " · tests running · ~12 min left",
    );
    expect(tests).toHaveAttribute("data-background", "tests");
    expect(tests).toHaveAttribute("data-ring", "progress");
    expect(tests).toHaveAttribute("data-tone", "warn"); // still the waiting dot
    expect(tests.getAttribute("title")?.split("\n").slice(0, 3)).toEqual([
      "Status: Waiting for you",
      "Background: A background test run is still going",
      expect.stringMatching(/^Run: (Full suite|Test run), 28 min so far$/),
    ]);
    const over = pill("waiting", "tests", OVER);
    expect(over.textContent).toBe("Waiting for you · tests running · 10 min over · +25%");
    expect(over).toHaveAttribute("data-ring", "over");
    const untimed = pill("waiting", "tests", null);
    expect(untimed.textContent).toBe("Waiting for you · tests running");
    expect(untimed.className).toMatch(/bgTests/);
    expect(untimed).toHaveAttribute(
      "title",
      "Status: Waiting for you\nBackground: A background test run is still going",
    );
    const other = pill("waiting", "other");
    expect(other.textContent).toBe("Waiting for you · background");
    expect(other.className).toMatch(/bgOther/);
    expect(other).toHaveAttribute(
      "title",
      "Status: Waiting for you\nBackground: Background work is still going",
    );
  });

  it("keeps the attention list's own words before the background", () => {
    const labelled = pill("waiting", "tests", null, "Needs approval");
    expect(labelled.textContent).toBe("Needs approval · tests running");
    expect(labelled.getAttribute("title")?.split("\n")[0]).toBe("Status: Needs approval");
  });

  it("keeps Working's words and shows only the ring, with the detail on hover", () => {
    const tests = pill("working", "tests", ESTIMATE);
    expect(tests.textContent).toBe("Working");
    expect(tests).toHaveAttribute("data-ring", "progress");
    expect(tests).toHaveAttribute("data-background", "tests");
    expect(tests.getAttribute("title")?.split("\n").slice(0, 2)).toEqual([
      "Status: Working",
      "Background: A background test run is still going",
    ]);
    expect(pill("working", "tests", OVER)).toHaveAttribute("data-ring", "over");
    const other = pill("working", "other");
    expect(other.textContent).toBe("Working");
    expect(other.className).toMatch(/bgOther/);
  });

  it("shows nothing on an Ended or Failed pill, nor without background", () => {
    for (const kind of ["ended", "failed"] as const) {
      const p = pill(kind, "tests", ESTIMATE);
      expect(p).not.toHaveAttribute("data-background");
      expect(p).not.toHaveAttribute("title");
    }
    for (const kind of ["waiting", "working"] as const) {
      const p = pill(kind, null, ESTIMATE);
      expect(p).not.toHaveAttribute("data-background");
      expect(p.textContent).toBe(kind === "waiting" ? "Waiting for you" : "Working");
    }
  });

  it("is idle only where the caller does not ask for the busy rows (Run details)", () => {
    const { container } = render(
      <AgentPill pill="waiting" background="tests" eta={ESTIMATE} now={TEST_NOW} />,
    );
    const p = container.querySelector("[data-tone]") as HTMLElement;
    expect(p.textContent).toBe("Waiting for you");
    expect(p).not.toHaveAttribute("data-background");
  });

  it("is idle's own words, unchanged", () => {
    expect(pill("idle", "tests", ESTIMATE).textContent).toBe("Waiting on tests · ~12 min left");
    expect(pill("idle", "tests", null)).toHaveAttribute("title", "A background test run is still going");
  });

  it("shows on the board for a top-level session, a subagent and a side session alike", () => {
    // (each at the top of its group: the grid's families start closed, and a run whose parent is not live hangs there)
    const runs = [
      run({ run_id: "top", ...waiting, background: "tests", eta: ESTIMATE }),
      run({ run_id: "sub", link: "subagent", ...waiting, background: "other" }),
      run({ run_id: "side", link: "side_session", background: "tests", eta: ESTIMATE }), // working
    ];
    renderWidget(def, { state: "ok", data: liveBody(runs) });
    expect(pillOf("top").textContent).toBe("Waiting for you · tests running · ~12 min left");
    expect(pillOf("sub").textContent).toBe("Waiting for you · background");
    expect(pillOf("side").textContent).toBe("Working");
    expect(pillOf("side")).toHaveAttribute("data-ring", "progress");
  });
});

describe("the family summary in the data layer", () => {
  it("parses a served summary, and turns a malformed or missing one into none", () => {
    const body = liveBody([
      run({ run_id: "a", ...idle, family: FAMILY }),
      run({ run_id: "b", ...idle, family: { ...FAMILY, helpers: 0 } }),
      run({ run_id: "c", ...idle, family: { ...FAMILY, over: "yes" } as never }),
      run({ run_id: "d", ...idle }), // an older server: no field
    ]);
    const parsed = agentsLiveSchema.parse(body);
    expect(parsed.groups.map((g) => g.runs[0]?.family ?? null)).toEqual([FAMILY, null, null, null]);
    const tree = parsed.tree?.nodes.find((n) => n.run_id === "a");
    expect(tree?.family ?? FAMILY).toEqual(FAMILY);
  });
});
