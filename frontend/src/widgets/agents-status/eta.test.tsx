import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import { agentsLiveSchema, runDetailSchema, type Eta, type RunDetail } from "@/api/agents";
import { AgentsPage } from "@/agents/AgentsPage";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import { agentsHandlers, DETAIL_RUN_ID, liveBody, run, runDetailBody, runDetailHandler } from "@/test/agents";
import { server } from "@/test/server";
import { NowContext } from "../clock";
import { renderWidget, TEST_NOW } from "../test-utils";
import { clockTime } from "@/lib/format";
import {
  AgentPill,
  etaBasis,
  etaDetail,
  etaMinutes,
  etaProgress,
  etaShort,
  HOVER_LEADS,
  pillTitle,
} from "./common";
import styles from "./Agents.module.css";
import def from "./index";

/* 5.2 ETA (docs/briefs/s5-2-eta.md), reworked by 5.2 TL (docs/briefs/s5-2-turn-label.md): an idle run waiting on its
 * background test run says when that run should finish in short words ("~12 min left", "over by 8 min"), its ring fills
 * like a progress circle toward the expected finish and turns into the dashed turning ring past it, and the hover has the
 * detail (the kind of run, a clock time, the basis, the last few runs). The clock is pinned (TEST_NOW) everywhere. */

const MIN = 60_000;
const startedAgo = (ms: number) => new Date(TEST_NOW - ms).toISOString();
const ESTIMATE: Eta = { started: startedAgo(28 * MIN), usual_s: 2400, range_s: null, runs: 8 };
const idle = { status: "idle", pill: "idle", background: "tests" } as const;

const board = () => screen.getByRole("tree", { name: "Live agents" });
/** The run's own status pill (its row's, never a child's). */
const pillOf = (runId: string) => {
  const item = within(board())
    .getAllByRole("treeitem")
    .find((el) => el.getAttribute("data-run-item") === runId) as HTMLElement;
  return (item.firstElementChild as HTMLElement).querySelector("[data-tone]") as HTMLElement;
};

beforeEach(() => {
  globalThis.localStorage.clear();
});

/** A clock time as the hover says it: with the weekday only when it is not on TEST_NOW's day. */
const clock = (ms: number) =>
  clockTime(Math.round(ms / 1000), new Date(ms).toDateString() !== new Date(TEST_NOW).toDateString());

describe("the estimate's progress", () => {
  const at = (usual: number, range: [number, number] | null, elapsedS: number) =>
    etaProgress(
      { started: startedAgo(0), usual_s: usual, range_s: range, runs: 8 },
      TEST_NOW + elapsedS * 1000,
    );

  it("fills from 0 at the start to 1 at the usual time, then is over", () => {
    expect(at(2400, null, 0)).toEqual({ fraction: 0, over: false });
    expect(at(2400, null, 600)).toEqual({ fraction: 0.25, over: false });
    expect(at(2400, null, 2399)?.over).toBe(false);
    expect(at(2400, null, 2400)).toEqual({ fraction: 1, over: true }); // the edge counts as over
    expect(at(2400, null, 9000)).toEqual({ fraction: 1, over: true }); // never past full
    expect(at(2400, null, -60)).toEqual({ fraction: 0, over: false }); // a start ahead of the clock counts as now
  });

  it("measures against the range's high end when the runs vary", () => {
    expect(at(1500, [600, 3000], 1500)).toEqual({ fraction: 0.5, over: false });
    expect(at(1500, [600, 3000], 3000)?.over).toBe(true);
  });

  it("is none for a start it can't read", () => {
    expect(etaProgress({ ...ESTIMATE, started: "soon" }, TEST_NOW)).toBeNull();
  });
});

describe("the estimate's words", () => {
  const at = (usual: number, range: [number, number] | null, elapsedS: number, runs = 8) =>
    etaShort({ started: startedAgo(0), usual_s: usual, range_s: range, runs }, TEST_NOW + elapsedS * 1000);

  it("says the minutes left, never 0 min, rounding half up", () => {
    expect(at(2400, null, 1680)).toBe("~12 min left");
    expect(at(2400, null, 2399)).toBe("~1 min left");
    expect(at(2400, null, 2400 - 90)).toBe("~2 min left");
    expect(at(2400, null, -60)).toBe("~40 min left");
  });

  it("says how far over from the moment the elapsed time equals the usual time, and by what share (5.2 TP)", () => {
    expect(at(2400, null, 2400)).toBe("1 min over"); // never "0 min over"; a share under 1% is not said
    expect(at(2400, null, 2400 + 8 * 60)).toBe("8 min over · +20%");
    expect(at(2400, null, 2400 + 11)).toBe("1 min over"); // 0.46%: rounds to 0, not said
    expect(at(2400, null, 2400 + 12)).toBe("1 min over · +1%"); // 0.5% rounds half up to 1%: said from there
    expect(at(2400, null, 2400 * 2)).toBe("40 min over · +100%");
  });

  it("gives a range when the runs vary a lot, up to its high end once past its low end, then over", () => {
    expect(at(1500, [600, 1500], 0)).toBe("~10–25 min left");
    expect(at(1500, [600, 1500], 599)).toBe("~1–15 min left");
    expect(at(1500, [600, 1500], 600)).toBe("up to 15 min left");
    expect(at(1500, [600, 1500], 1500 + 180)).toBe("3 min over · +12%"); // past the high end, a share of the usual
    expect(at(1500, [1480, 1500], 0)).toBe("~25 min left"); // both ends round to the same minute
  });

  it("says nothing for a start it can't read", () => {
    expect(etaShort({ ...ESTIMATE, started: "soon" }, TEST_NOW)).toBeNull();
  });

  it("says what the estimate rests on", () => {
    expect(etaBasis(ESTIMATE)).toBe("Usual time: about 40 min for this kind of run here (last 8 runs)");
    expect(etaBasis({ ...ESTIMATE, scope: "suite", range_s: [1200, 2700], runs: 5 })).toBe(
      "Usual time: 20–45 min for a full suite here (last 5 runs)",
    );
    expect(etaBasis({ ...ESTIMATE, scope: "focused" })).toBe(
      "Usual time: about 40 min for a focused run here (last 8 runs)",
    );
    expect(etaMinutes(20)).toBe(1);
  });
});

describe("the estimate's hover detail", () => {
  const started = TEST_NOW - 28 * MIN;
  const RECENT: [string, number][] = [
    [new Date(TEST_NOW - 300 * MIN).toISOString(), 2100],
    [new Date(TEST_NOW - 200 * MIN).toISOString(), 2400],
    [new Date(TEST_NOW - 150 * MIN).toISOString(), 2520],
    [new Date(TEST_NOW - 100 * MIN).toISOString(), 2280],
    [new Date(TEST_NOW - 50 * MIN).toISOString(), 2700],
  ];

  it("says the kind of run, how long it has gone, when it should be done, the basis and the last four runs", () => {
    const detail = etaDetail({ ...ESTIMATE, scope: "suite", recent: RECENT }, TEST_NOW);
    expect(detail?.split("\n")).toEqual([
      "Run: Full suite, 28 min so far",
      `Expected: done around ${clock(started + 2400 * 1000)}, from past runs`,
      "Usual time: about 40 min for a full suite here (last 8 runs)",
      `Recent runs: 45 min at ${clock(TEST_NOW - 50 * MIN)}, 38 min at ${clock(TEST_NOW - 100 * MIN)}, ` +
        `42 min at ${clock(TEST_NOW - 150 * MIN)}, 40 min at ${clock(TEST_NOW - 200 * MIN)}`, // newest first
    ]);
  });

  it("names a focused run, gives a range as two clock times, and says was due once over", () => {
    const ranged = etaDetail({ ...ESTIMATE, scope: "focused", range_s: [600, 1500] }, TEST_NOW);
    expect(ranged?.split("\n")).toEqual([
      "Run: Focused run, 28 min so far",
      `Expected: was due between ${clock(started + 600_000)} and ${clock(started + 1_500_000)}, from past runs`,
      "Usual time: 10–25 min for a focused run here (last 8 runs)",
    ]); // no recent list: no recent-runs line
  });

  it("says Test run for an older server's estimate without a scope, and keeps a run time with an unreadable end", () => {
    const old = etaDetail({ ...ESTIMATE, recent: [["x", 600]] }, TEST_NOW);
    expect(old?.split("\n")[0]).toBe("Run: Test run, 28 min so far");
    expect(old?.split("\n")[3]).toBe("Recent runs: 10 min");
    expect(etaDetail({ ...ESTIMATE, started: "soon" }, TEST_NOW)).toBeNull();
  });

  it("says under 1 min for a run that has just started, never 0 min", () => {
    const fresh = etaDetail({ ...ESTIMATE, started: startedAgo(35_000) }, TEST_NOW);
    expect(fresh?.split("\n")[0]).toBe("Run: Test run, under 1 min so far");
  });

  it("adds the weekday to a time on another day", () => {
    const longAgo = etaDetail({ ...ESTIMATE, started: startedAgo(30 * 60 * MIN) }, TEST_NOW);
    expect(longAgo?.split("\n")[1]).toMatch(
      /^Expected: was due around [A-Z][a-z]{2} \d\d:\d\d, from past runs$/,
    );
  });
});

/* 5.2 RW (the user, 2026-12-01): every line of the test run's hover opens with a short fixed lead word, the same on the
 * Running now row, the grid's Agents widget and Run details. One test per lead word, then a realistic mixed history. */
describe("the hover's lead words", () => {
  const started = TEST_NOW - 28 * MIN;
  const FULL: Eta = {
    started: startedAgo(28 * MIN),
    usual_s: 2400,
    range_s: [1800, 3000],
    runs: 6,
    scope: "suite",
    recent: [[new Date(TEST_NOW - 90 * MIN).toISOString(), 2520]],
    progress: { done: 3410, total: 5500, failed: 2, paced: true, run_s: 1680 },
  };
  const lines = (eta: Eta) => etaDetail(eta, TEST_NOW)?.split("\n") ?? [];
  const lineWith = (eta: Eta, lead: string) => lines(eta).filter((l) => l.startsWith(`${lead} `));

  it("Status: the pill's own state first (idle: the background; busy: its words, then Background:)", () => {
    const idleTitle = pillTitle(null, "A background test run is still going", etaDetail(FULL, TEST_NOW));
    expect(idleTitle.split("\n")[0]).toBe("Status: A background test run is still going");
    const waiting = pillTitle("Waiting for you", "A background test run is still going", null);
    expect(waiting.split("\n")).toEqual([
      "Status: Waiting for you",
      "Background: A background test run is still going",
    ]);
  });

  it("a one-line title stays a plain sentence (nothing to tell apart)", () => {
    expect(pillTitle(null, "A background test run is still going", null)).toBe(
      "A background test run is still going",
    );
  });

  it("Run: the kind of run and how long it has gone", () => {
    expect(lineWith(FULL, "Run:")).toEqual(["Run: Full suite, 28 min so far"]);
  });

  it("Expected: when it should be done, as clock times (and left out with no history)", () => {
    expect(lineWith(FULL, "Expected:")).toEqual([
      `Expected: usually done between ${clock(started + 1_800_000)} and ${clock(started + 3_000_000)}, from past runs`,
    ]);
    expect(lineWith({ ...FULL, usual_s: null, range_s: null, runs: 0 }, "Expected:")).toEqual([]);
  });

  it("Progress: the run's own count", () => {
    expect(lineWith(FULL, "Progress:")).toEqual([
      "Progress: 3,410 of 5,500 tests finished, 2 failed (the run's own count)",
    ]);
  });

  it("Time left: at this run's own pace, with a clock time", () => {
    expect(lineWith(FULL, "Time left:")).toEqual([
      `Time left: about 17 min at this run's own pace, around ${clock(TEST_NOW + 1680 * (2090 / 3410) * 1000)}`,
    ]);
  });

  it("Usual time: this kind's history, named as such", () => {
    expect(lineWith(FULL, "Usual time:")).toEqual([
      "Usual time: 30–50 min for a full suite here (last 6 runs)",
    ]);
    expect(lineWith({ ...FULL, usual_s: null, range_s: null, runs: 0 }, "Usual time:")).toEqual([
      "Usual time: none yet (no earlier runs of this kind here)",
    ]);
  });

  it("Recent runs: this kind's last runs, newest first", () => {
    expect(lineWith(FULL, "Recent runs:")).toEqual([`Recent runs: 42 min at ${clock(TEST_NOW - 90 * MIN)}`]);
  });

  it("every line has exactly one lead word, in a fixed order", () => {
    const leads = lines(FULL).map((l) => Object.values(HOVER_LEADS).find((lead) => l.startsWith(`${lead} `)));
    expect(leads).toEqual(["Run:", "Expected:", "Progress:", "Time left:", "Usual time:", "Recent runs:"]);
  });

  it("a realistic mixed history (focused and full runs interleaved) never gives a usual time that contradicts Expected", () => {
    // The server keeps one history per repo and kind (core/agents/eta.py): a full suite's estimate is timed from full
    // suites only, a focused run's from focused runs only, however the two interleave. Replay a day of both: focused
    // runs of 3, 8 and 5 min between full suites of about 72 min, with a restart and a run still going.
    const day: { scope: "suite" | "focused"; s: number }[] = [
      { scope: "focused", s: 180 },
      { scope: "suite", s: 4300 },
      { scope: "focused", s: 480 },
      { scope: "focused", s: 300 },
      { scope: "suite", s: 4380 },
      { scope: "focused", s: 240 },
      { scope: "suite", s: 4260 },
      { scope: "focused", s: 420 },
    ];
    for (const scope of ["suite", "focused"] as const) {
      const own = day.filter((r) => r.scope === scope).map((r) => r.s);
      const low = Math.min(...own);
      const high = Math.max(...own);
      for (const elapsedMin of [1, 4, 30, 80]) {
        const eta: Eta = {
          started: startedAgo(elapsedMin * MIN),
          usual_s: own[Math.floor(own.length / 2)] ?? low,
          range_s: [low, high],
          runs: own.length,
          scope,
          recent: own.map((s, i) => [new Date(TEST_NOW - (200 - i * 20) * MIN).toISOString(), s]),
        };
        const begun = TEST_NOW - elapsedMin * MIN;
        const expected = lineWith(eta, "Expected:")[0] ?? "";
        const usual = lineWith(eta, "Usual time:")[0] ?? "";
        // Expected's two clock times are the start plus the usual time's two ends: one range, said twice
        expect(expected).toMatch(
          new RegExp(
            `between ${clock(begun + low * 1000)} and ${clock(begun + high * 1000)}, from past runs$`,
          ),
        );
        expect(usual).toBe(
          `Usual time: ${String(etaMinutes(low))}–${String(etaMinutes(high))} min for ` +
            `${scope === "suite" ? "a full suite" : "a focused run"} here (last ${String(own.length)} runs)`,
        );
        // and the recent runs listed are all this kind's (a full suite never lists a 3 min focused run)
        const recent = (lineWith(eta, "Recent runs:")[0] ?? "").match(/(\d+) min/g) ?? [];
        for (const m of recent) {
          const minutes = Number.parseInt(m, 10);
          expect(minutes).toBeGreaterThanOrEqual(etaMinutes(low));
          expect(minutes).toBeLessThanOrEqual(etaMinutes(high));
        }
      }
    }
  });
});

describe("the pill's ring", () => {
  const pillWith = (eta: Eta | null, etaWords = true) => {
    const { container } = render(
      <AgentPill pill="idle" background="tests" eta={eta} now={TEST_NOW} etaWords={etaWords} />,
    );
    return container.firstElementChild as HTMLElement;
  };

  it("fills toward the usual time: the progress ring, as far as the time passed", () => {
    const pill = pillWith(ESTIMATE); // 28 of 40 min
    expect(pill).toHaveAttribute("data-ring", "progress");
    expect(pill).toHaveClass(styles["bgProgress"] as string);
    expect(pill).not.toHaveClass(styles["bgTests"] as string);
    expect(pill.style.getPropertyValue("--bg-fill")).toBe("0.700");
    expect(pill).toHaveTextContent("Waiting on tests · ~12 min left");
  });

  it("starts empty and turns into the dashed turning ring from the usual time on", () => {
    expect(pillWith({ ...ESTIMATE, started: startedAgo(0) }).style.getPropertyValue("--bg-fill")).toBe(
      "0.000",
    );
    const over = pillWith({ ...ESTIMATE, started: startedAgo(48 * MIN) });
    expect(over).toHaveAttribute("data-ring", "over");
    expect(over).toHaveClass(styles["bgTests"] as string);
    expect(over.style.getPropertyValue("--bg-fill")).toBe("");
    expect(over).toHaveTextContent("Waiting on tests · 8 min over · +20%");
  });

  it("keeps the dashed ring without an estimate or with a start it can't read", () => {
    for (const eta of [null, { ...ESTIMATE, started: "soon" }]) {
      const pill = pillWith(eta);
      expect(pill).not.toHaveAttribute("data-ring");
      expect(pill).toHaveClass(styles["bgTests"] as string);
      expect(pill).toHaveTextContent(/^Waiting on tests$/);
      document.body.innerHTML = "";
    }
  });

  it("keeps the ring but leaves the words and the detail out where the caller says the estimate itself", () => {
    const pill = pillWith(ESTIMATE, false);
    expect(pill).toHaveAttribute("data-ring", "progress");
    expect(pill).toHaveTextContent(/^Waiting on tests$/);
    expect(pill).toHaveAttribute("title", "A background test run is still going");
  });

  it("never animates the filling ring, so it fills the same under reduced motion", () => {
    const css = readFileSync(resolve(process.cwd(), "src/widgets/agents-status/Agents.module.css"), "utf8");
    const rule = /\.bgProgress > :first-child::after \{([^}]*)\}/.exec(css);
    expect(rule?.[1]).toContain("--bg-fill");
    expect(rule?.[1]).not.toMatch(/animation|transition/);
  });
});

describe("the Running card's pill with an estimate", () => {
  it("adds the minutes left after tests running, and the title says the basis", () => {
    renderWidget(def, { state: "ok", data: liveBody([run({ run_id: "a", ...idle, eta: ESTIMATE })]) });
    const pill = pillOf("a");
    expect(pill).toHaveTextContent(/^Waiting on tests · ~12 min left$/);
    expect(pill).toHaveAttribute(
      "title",
      "Status: A background test run is still going\nRun: Test run, 28 min so far\n" +
        `Expected: done around ${clock(TEST_NOW + 12 * MIN)}, from past runs\n` +
        "Usual time: about 40 min for this kind of run here (last 8 runs)",
    );
    expect(pill).toHaveAttribute("data-background", "tests");
    expect(pill).toHaveAttribute("data-ring", "progress");
  });

  it("says how far over past the usual time, and a range when the runs vary", () => {
    renderWidget(def, {
      state: "ok",
      data: liveBody([
        run({ run_id: "b", ...idle, eta: { ...ESTIMATE, started: startedAgo(45 * MIN) } }),
        run({
          run_id: "c",
          ...idle,
          eta: { ...ESTIMATE, started: startedAgo(0), range_s: [600, 1500], runs: 4 },
        }),
      ]),
    });
    expect(pillOf("b")).toHaveTextContent(/^Waiting on tests · 5 min over · \+13%$/);
    expect(pillOf("b")).toHaveAttribute("data-ring", "over");
    expect(pillOf("c")).toHaveTextContent(/^Waiting on tests · ~10–25 min left$/);
    expect(pillOf("c").getAttribute("title")?.split("\n").slice(-1)).toEqual([
      "Usual time: 10–25 min for this kind of run here (last 4 runs)",
    ]);
  });

  it("says nothing extra without enough history, from an older server, on a stale run or for other work", () => {
    renderWidget(def, {
      state: "ok",
      data: liveBody([
        run({ run_id: "d", ...idle, eta: null }),
        run({ run_id: "e", ...idle }), // an older server: no field
        run({ run_id: "f", ...idle, background: "other", eta: ESTIMATE }), // (a planted estimate on other work)
        run({ run_id: "g", status: "working", pill: "working", background: null, eta: ESTIMATE }),
        run({
          run_id: "h",
          ...idle,
          stale: true,
          eta: ESTIMATE,
          children: [run({ run_id: "h1", link: "subagent" })],
        }),
      ]),
    });
    for (const id of ["d", "e"]) {
      expect(pillOf(id)).toHaveTextContent(/^Waiting on tests$/);
      expect(pillOf(id)).toHaveAttribute("title", "A background test run is still going");
      expect(pillOf(id)).not.toHaveAttribute("data-ring");
    }
    expect(pillOf("f")).toHaveTextContent(/^Idle · background$/);
    expect(pillOf("g")).toHaveTextContent(/^Working$/);
    expect(pillOf("h")).not.toHaveTextContent(/min/);
  });

  it("reads a malformed estimate as none, never failing the board", () => {
    const body = liveBody([run({ run_id: "a", ...idle })]);
    const planted = (eta: unknown) => {
      const raw = JSON.parse(JSON.stringify(body)) as { groups: { runs: Record<string, unknown>[] }[] };
      const first = raw.groups[0]?.runs[0];
      if (first === undefined) throw new Error("no run");
      first["eta"] = eta;
      return agentsLiveSchema.parse(raw).groups[0]?.runs[0]?.eta;
    };
    expect(planted(ESTIMATE)).toEqual(ESTIMATE);
    for (const bad of [
      "soon",
      { ...ESTIMATE, usual_s: -1 },
      { ...ESTIMATE, usual_s: 1.5 },
      { ...ESTIMATE, range_s: [1] },
      { ...ESTIMATE, runs: 9 },
      { ...ESTIMATE, started: "x".repeat(31) },
    ])
      expect(planted(bad)).toBeNull();
  });
});

describe("Run details with an estimate", () => {
  const MAIN = DETAIL_RUN_ID;

  beforeEach(() => {
    resetStores();
    mockApi();
    server.use(...agentsHandlers({ live: liveBody([run({ run_id: MAIN, status: "idle", pill: "idle" })]) }));
  });

  async function openDetail(detail: RunDetail) {
    server.use(runDetailHandler(() => runDetailSchema.parse(detail)));
    const user = userEvent.setup();
    renderApp(
      <NowContext.Provider value={TEST_NOW}>
        <AgentsPage />
      </NowContext.Provider>,
    );
    await screen.findByRole("tree", { name: "Live agents" });
    await user.click(screen.getAllByRole("button", { name: "Run details" })[0] as HTMLElement);
    const panel = await screen.findByRole("region", { name: "Run details" });
    await within(panel).findByRole("heading", { name: /^Status history/ });
    return panel.querySelector("[data-run-summary]") as HTMLElement;
  }

  it("says the Running card's words once, on the status line, with the basis as its title", async () => {
    const head = await openDetail(runDetailBody({ run: { ...idle, eta: ESTIMATE }, children: [] }));
    expect(head.querySelector("[data-tone]")).toHaveTextContent(/^Waiting on tests$/); // (not twice)
    const line = head.querySelector("[data-run-eta]");
    expect(line).toHaveTextContent(/^· ~12 min left$/);
    expect(line?.getAttribute("title")?.split("\n")).toEqual([
      "Run: Test run, 28 min so far", // (the same lead words as the Running card's hover)
      `Expected: done around ${clock(TEST_NOW + 12 * MIN)}, from past runs`,
      "Usual time: about 40 min for this kind of run here (last 8 runs)",
    ]);
    const ring = head.querySelector("[data-tone]");
    expect(ring).toHaveAttribute("data-ring", "progress"); // the ring, without the words or the detail
    expect(ring).toHaveAttribute("title", "A background test run is still going");
    expect((head.querySelector("p") as HTMLElement).textContent).toMatch(/^Waiting on tests for /);
  });

  it("shows no estimate line without one, on a stale run, or on other background work", async () => {
    for (const fields of [
      { ...idle, eta: null },
      { ...idle, stale: true, eta: ESTIMATE },
      { ...idle, background: "other" as const, eta: ESTIMATE },
    ]) {
      const head = await openDetail(runDetailBody({ run: fields, children: [] }));
      expect(head.querySelector("[data-run-eta]")).toBeNull();
      expect(head.querySelector("[data-tone]")).not.toHaveTextContent(/min left|min over/);
      document.body.innerHTML = "";
    }
  });
});
