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
import {
  AgentPill,
  etaCounts,
  etaDetail,
  etaPace,
  etaPercent,
  etaProgress,
  etaShort,
  etaSummary,
} from "./common";
import styles from "./Agents.module.css";
import def from "./index";

/* 5.2 TP (docs/briefs/s5-2-tp-test-progress.md): while a test run goes, its ring fills by how much of the run is done
 * (the recorder's live counts, served as the estimate's `progress`) instead of by the time passed, and its words say the
 * share ("62% · ~12 min left"); Run details' status line says the counts ("62% · 3,410 of 5,500 · 2 failed"), the failed
 * count only above 0, and the hover says what the share rests on. Without counts, the time-based look is unchanged.
 * The clock is pinned (TEST_NOW) everywhere. */

const MIN = 60_000;
const startedAgo = (ms: number) => new Date(TEST_NOW - ms).toISOString();
const BASE: Eta = { started: startedAgo(28 * MIN), usual_s: 2400, range_s: null, runs: 8 }; // 28 of 40 min
const COUNTED: Eta = { ...BASE, progress: { done: 3410, total: 5500, failed: 0 } }; // 62%
const OVER: Eta = {
  ...BASE,
  started: startedAgo(48 * MIN),
  progress: { done: 5200, total: 5500, failed: 3 },
};
const idle = { status: "idle", pill: "idle", background: "tests" } as const;

const pillWith = (eta: Eta | null, etaWords = true) => {
  const { container } = render(
    <AgentPill pill="idle" background="tests" eta={eta} now={TEST_NOW} etaWords={etaWords} />,
  );
  return container.firstElementChild as HTMLElement;
};

beforeEach(() => {
  globalThis.localStorage.clear();
});

describe("the run's own counts", () => {
  it("are used only when whole and consistent", () => {
    expect(etaCounts(COUNTED)).toEqual({ done: 3410, total: 5500, failed: 0 });
    for (const progress of [
      null,
      undefined,
      { done: 1, total: 0, failed: 0 },
      { done: 11, total: 10, failed: 0 },
      { done: 1, total: 10, failed: 11 },
      { done: -1, total: 10, failed: 0 },
    ])
      expect(etaCounts({ ...BASE, progress })).toBeNull();
  });

  it("give the share in whole percent, rounded down, 100% only when every test has finished", () => {
    expect(etaPercent({ done: 3410, total: 5500, failed: 0 })).toBe(62);
    expect(etaPercent({ done: 5499, total: 5500, failed: 0 })).toBe(99);
    expect(etaPercent({ done: 5500, total: 5500, failed: 0 })).toBe(100);
    expect(etaPercent({ done: 0, total: 5500, failed: 0 })).toBe(0);
  });

  it("fill the ring by done over total, and the clock still says when it is over", () => {
    expect(etaProgress(COUNTED, TEST_NOW)).toEqual({ fraction: 3410 / 5500, over: false, counted: true });
    expect(etaProgress(OVER, TEST_NOW)).toEqual({ fraction: 5200 / 5500, over: true, counted: true });
    expect(etaProgress(BASE, TEST_NOW)).toEqual({ fraction: 0.7, over: false }); // no counts: the time, as before
  });
});

describe("the pill's ring with the run's own counts", () => {
  it("fills by progress, not by the time passed", () => {
    const pill = pillWith(COUNTED);
    expect(pill).toHaveAttribute("data-ring", "progress");
    expect(pill).toHaveAttribute("data-ring-basis", "count");
    expect(pill).toHaveClass(styles["bgProgress"] as string);
    expect(pill.style.getPropertyValue("--bg-fill")).toBe("0.620"); // (the time alone would say 0.700)
    expect(pill).toHaveTextContent(/^Waiting on tests · 62% · ~12 min left$/);
  });

  it("keeps filling past the usual time, and the words say by how much it is over", () => {
    const pill = pillWith(OVER);
    expect(pill).toHaveAttribute("data-ring", "progress"); // not the dashed ring: the count still says how far
    expect(pill.style.getPropertyValue("--bg-fill")).toBe("0.945");
    expect(pill).toHaveTextContent(/^Waiting on tests · 94% · 8 min over · \+20%$/);
  });

  it("keeps today's time-based look without counts", () => {
    const pill = pillWith(BASE);
    expect(pill).toHaveAttribute("data-ring-basis", "time");
    expect(pill.style.getPropertyValue("--bg-fill")).toBe("0.700");
    expect(pill).toHaveTextContent(/^Waiting on tests · ~12 min left$/);
    const over = pillWith({ ...BASE, started: startedAgo(48 * MIN) });
    expect(over).toHaveAttribute("data-ring", "over");
    expect(over).toHaveClass(styles["bgTests"] as string);
    expect(over).toHaveTextContent(/^Waiting on tests · 8 min over · \+20%$/);
  });

  it("keeps a malformed count out: the time-based look", () => {
    const pill = pillWith({ ...BASE, progress: { done: 9, total: 5, failed: 0 } });
    expect(pill).toHaveAttribute("data-ring-basis", "time");
    expect(pill).toHaveTextContent(/^Waiting on tests · ~12 min left$/);
  });

  it("keeps the ring and leaves the share out where the caller says the estimate itself", () => {
    const pill = pillWith(COUNTED, false);
    expect(pill).toHaveAttribute("data-ring-basis", "count");
    expect(pill).toHaveTextContent(/^Waiting on tests$/);
  });
});

describe("the words at each level", () => {
  it("the glance: the share before the time words", () => {
    expect(etaShort(COUNTED, TEST_NOW)).toBe("62% · ~12 min left");
    expect(etaShort(OVER, TEST_NOW)).toBe("94% · 8 min over · +20%");
    expect(etaShort(BASE, TEST_NOW)).toBe("~12 min left");
  });

  it("the summary: the counts, the failed count only above 0", () => {
    expect(etaSummary(COUNTED, TEST_NOW)).toBe("62% · 3,410 of 5,500 · ~12 min left");
    expect(etaSummary(OVER, TEST_NOW)).toBe("94% · 5,200 of 5,500 · 3 failed · 8 min over · +20%");
    expect(etaSummary(BASE, TEST_NOW)).toBe("~12 min left");
    expect(etaSummary({ ...BASE, started: "soon" }, TEST_NOW)).toBeNull();
  });

  it("the % over at the usual time, below it and past it", () => {
    const at = (elapsedMin: number) =>
      etaShort({ ...COUNTED, started: startedAgo(elapsedMin * MIN) }, TEST_NOW);
    expect(at(39)).toBe("62% · ~1 min left"); // below: no overrun words
    expect(at(40)).toBe("62% · 1 min over"); // at: over, but a share under 1% is not said
    expect(at(52)).toBe("62% · 12 min over · +30%"); // past: 12 of 40 min
    expect(at(56)).toBe("62% · 16 min over · +40%");
  });

  it("measures the share over from the same point as the minutes: the range's high end when there is one", () => {
    // usual 5 min, range 4–8 min, 9 min gone: 1 min past the high end, 13% of 8 min (never "+20%" of the usual 5)
    const eta: Eta = { started: startedAgo(9 * MIN), usual_s: 300, range_s: [240, 480], runs: 5 };
    expect(etaShort(eta, TEST_NOW)).toBe("1 min over · +13%");
  });

  it("the hover: what the share rests on, before the time basis", () => {
    expect(etaDetail(COUNTED, TEST_NOW)?.split("\n").slice(2)).toEqual([
      "Progress: 3,410 of 5,500 tests finished (the run's own count)",
      "Usual time: about 40 min for this kind of run here (last 8 runs)",
    ]);
    expect(etaDetail(OVER, TEST_NOW)?.split("\n")[2]).toBe(
      "Progress: 5,200 of 5,500 tests finished, 3 failed (the run's own count)",
    );
    expect(etaDetail(BASE, TEST_NOW)?.split("\n")).toHaveLength(3); // no counts: no Progress line
  });
});

/* The user, 2026-12-01: under load (parallel builders) the history is too short, so once the counts are enough to go
 * by (the server's `paced`: 5% done and 30 s measured) the time left comes from the run's own rate,
 * run_s x (total - done) / done, and "over" is said only while the pace is unknown. */
const HALF_SPEED: Eta = {
  ...BASE,
  started: startedAgo(48 * MIN), // past the usual 40 min...
  progress: { done: 2750, total: 5500, failed: 0, run_s: 48 * 60, paced: true }, // ...and half done: half speed
};

describe("the run's own pace", () => {
  it("a run at half speed reads its time left from its rate, not over", () => {
    expect(etaPace(HALF_SPEED)).toBe(48 * 60);
    expect(etaShort(HALF_SPEED, TEST_NOW)).toBe("50% · about 48 min left");
    expect(etaSummary(HALF_SPEED, TEST_NOW)).toBe("50% · 2,750 of 5,500 · about 48 min left");
    const pill = pillWith(HALF_SPEED);
    expect(pill).toHaveAttribute("data-ring", "progress");
    expect(pill).toHaveTextContent(/^Waiting on tests · 50% · about 48 min left$/);
    expect(pill).not.toHaveTextContent(/over/);
  });

  it("is also used before the usual time: a fast run says its own, shorter time", () => {
    const fast: Eta = {
      ...BASE,
      progress: { done: 5000, total: 5500, failed: 0, run_s: 28 * 60, paced: true },
    };
    expect(etaShort(fast, TEST_NOW)).toBe("90% · about 3 min left"); // 28 x 500 / 5000 = 2.8 min (history: ~12)
  });

  it("below the floor falls back to the history's words, over included", () => {
    const early: Eta = {
      ...HALF_SPEED,
      progress: { done: 200, total: 5500, failed: 0, run_s: 48 * 60, paced: false },
    };
    expect(etaPace(early)).toBeNull();
    expect(etaShort(early, TEST_NOW)).toBe("3% · 8 min over · +20%");
    const missing: Eta = { ...HALF_SPEED, progress: { done: 2750, total: 5500, failed: 0 } }; // an older server
    expect(etaShort(missing, TEST_NOW)).toBe("50% · 8 min over · +20%");
  });

  it("a stalled run (its counts gone stale on the server) drops to unknown, never a frozen time left", () => {
    const stalled: Eta = { ...HALF_SPEED, progress: null };
    expect(etaPace(stalled)).toBeNull();
    expect(etaShort(stalled, TEST_NOW)).toBe("8 min over · +20%");
    expect(pillWith(stalled)).toHaveAttribute("data-ring", "over");
  });

  it("never divides by nothing or reads a malformed pace", () => {
    const at = (progress: Eta["progress"]) => etaPace({ ...BASE, progress });
    expect(at({ done: 0, total: 5500, failed: 0, run_s: 600, paced: true })).toBeNull();
    expect(at({ done: 10, total: 100, failed: 0, paced: true })).toBeNull();
    expect(at({ done: 10, total: 100, failed: 0, run_s: -1, paced: true })).toBeNull();
    expect(at({ done: 100, total: 100, failed: 0, run_s: 600, paced: true })).toBe(0);
  });

  it("says under 1 min in the last half minute and at 100%, never 0 or over", () => {
    const at = (done: number, runS: number) =>
      etaShort(
        { ...HALF_SPEED, progress: { done, total: 5500, failed: 0, run_s: runS, paced: true } },
        TEST_NOW,
      );
    expect(at(5500, 600)).toBe("100% · under 1 min left");
    expect(at(5450, 600)).toBe("99% · under 1 min left"); // 600 x 50 / 5,450 = 5.5 s
    expect(at(5000, 300)).toBe("90% · about 1 min left"); // 300 x 500 / 5,000 = 30 s
  });

  it("the hover keeps the history as the basis and adds the pace", () => {
    const lines = etaDetail(HALF_SPEED, TEST_NOW)?.split("\n") ?? [];
    expect(lines[1]).toMatch(/^Expected: usually done around /); // never "was due" while the run moves
    expect(etaDetail({ ...HALF_SPEED, progress: null }, TEST_NOW)).toMatch(/\nExpected: was due around /);
    expect(lines.slice(2)).toEqual([
      "Progress: 2,750 of 5,500 tests finished (the run's own count)",
      expect.stringMatching(/^Time left: about 48 min at this run's own pace, around \S+$/),
      "Usual time: about 40 min for this kind of run here (last 8 runs)",
    ]);
  });

  it("the schema keeps the counts when the pace keys are malformed", () => {
    const body = liveBody([run({ run_id: "a", ...idle })]);
    const raw = JSON.parse(JSON.stringify(body)) as { groups: { runs: Record<string, unknown>[] }[] };
    const first = raw.groups[0]?.runs[0];
    if (first === undefined) throw new Error("no run");
    first["eta"] = { ...BASE, progress: { done: 9, total: 10, failed: 0, run_s: "soon", paced: "yes" } };
    const eta = agentsLiveSchema.parse(raw).groups[0]?.runs[0]?.eta;
    expect(eta?.progress).toMatchObject({ done: 9, total: 10, failed: 0 });
    expect(eta && etaPace(eta)).toBeNull();
  });
});

/* Planner fix: progress never rides on the history. A first-ever or scope-less test run (no history: usual_s null,
 * runs 0) still shows its own count, then its own pace; never a guess and never "over". */
const NO_HISTORY: Eta = {
  started: startedAgo(5 * MIN),
  usual_s: null,
  range_s: null,
  runs: 0,
  scope: null,
  recent: [],
  progress: { done: 3410, total: 5500, failed: 0, run_s: 10, paced: false }, // not paced yet
};
const NO_HISTORY_PACED: Eta = {
  ...NO_HISTORY,
  progress: { done: 3410, total: 5500, failed: 2, run_s: 290, paced: true }, // 290 x 2,090 / 3,410 = 178 s
};

describe("a test run with no history", () => {
  it("shows its share alone before the pace is known: no guess, no over", () => {
    expect(etaShort(NO_HISTORY, TEST_NOW)).toBe("62%");
    expect(etaSummary(NO_HISTORY, TEST_NOW)).toBe("62% · 3,410 of 5,500");
    const pill = pillWith(NO_HISTORY);
    expect(pill).toHaveTextContent(/^Waiting on tests · 62%$/);
    expect(pill).toHaveAttribute("data-ring", "progress");
    expect(pill).toHaveAttribute("data-ring-basis", "count");
    expect(pill.style.getPropertyValue("--bg-fill")).toBe("0.620");
    // long past any time it could have been "due": still never over
    expect(etaShort({ ...NO_HISTORY, started: startedAgo(600 * MIN) }, TEST_NOW)).toBe("62%");
  });

  it("then reads its own pace, with the failed count on the summary", () => {
    expect(etaShort(NO_HISTORY_PACED, TEST_NOW)).toBe("62% · about 3 min left");
    expect(etaSummary(NO_HISTORY_PACED, TEST_NOW)).toBe("62% · 3,410 of 5,500 · 2 failed · about 3 min left");
    expect(pillWith(NO_HISTORY_PACED)).toHaveTextContent(/^Waiting on tests · 62% · about 3 min left$/);
  });

  it("says in the hover that there is nothing to time it by, and names no expected finish", () => {
    const lines = etaDetail(NO_HISTORY_PACED, TEST_NOW)?.split("\n") ?? [];
    expect(lines[0]).toMatch(/^Run: (Test run|Full suite|Focused run), 5 min so far$/);
    expect(lines.slice(1)).toEqual([
      "Progress: 3,410 of 5,500 tests finished, 2 failed (the run's own count)",
      expect.stringMatching(/^Time left: about 3 min at this run's own pace, around \S+$/),
      "Usual time: none yet (no earlier runs of this kind here)",
    ]);
    expect(etaDetail(NO_HISTORY, TEST_NOW)).not.toMatch(/due|over|Expected/);
  });

  it("is read from the server only with its counts, 0 runs and no range", () => {
    const body = liveBody([run({ run_id: "a", ...idle })]);
    const planted = (e: unknown) => {
      const raw = JSON.parse(JSON.stringify(body)) as { groups: { runs: Record<string, unknown>[] }[] };
      const first = raw.groups[0]?.runs[0];
      if (first === undefined) throw new Error("no run");
      first["eta"] = e;
      return agentsLiveSchema.parse(raw).groups[0]?.runs[0]?.eta;
    };
    expect(planted(NO_HISTORY)?.progress?.done).toBe(3410);
    for (const bad of [
      { ...NO_HISTORY, progress: null },
      { ...NO_HISTORY, runs: 3 },
      { ...NO_HISTORY, range_s: [60, 120] },
      { ...BASE, runs: 0 },
    ])
      expect(planted(bad)).toBeNull();
  });
});

describe("the Running card's row", () => {
  it("shows the share on the pill and the counts in its hover", () => {
    renderWidget(def, { state: "ok", data: liveBody([run({ run_id: "a", ...idle, eta: OVER })]) });
    const item = within(screen.getByRole("tree", { name: "Live agents" }))
      .getAllByRole("treeitem")
      .find((el) => el.getAttribute("data-run-item") === "a") as HTMLElement;
    const pill = (item.firstElementChild as HTMLElement).querySelector("[data-tone]") as HTMLElement;
    expect(pill).toHaveTextContent(/^Waiting on tests · 94% · 8 min over · \+20%$/);
    expect(pill).toHaveAttribute("data-ring-basis", "count");
    expect(pill.getAttribute("title")).toContain("5,200 of 5,500 tests finished, 3 failed");
  });

  it("reads a malformed progress as none and keeps the estimate", () => {
    const body = liveBody([run({ run_id: "a", ...idle })]);
    const planted = (progress: unknown) => {
      const raw = JSON.parse(JSON.stringify(body)) as { groups: { runs: Record<string, unknown>[] }[] };
      const first = raw.groups[0]?.runs[0];
      if (first === undefined) throw new Error("no run");
      first["eta"] = { ...BASE, progress };
      return agentsLiveSchema.parse(raw).groups[0]?.runs[0]?.eta;
    };
    expect(planted(COUNTED.progress)?.progress).toEqual(COUNTED.progress);
    for (const bad of [
      "62%",
      { done: 11, total: 10, failed: 0 },
      { done: 1, total: 10, failed: 11 },
      { done: 1, total: 0, failed: 0 },
      { done: 1.5, total: 10, failed: 0 },
      { done: 1, total: 10 },
      { done: 1, total: 20_000_000, failed: 0 },
    ]) {
      const eta = planted(bad);
      expect(eta?.progress).toBeNull();
      expect(eta?.usual_s).toBe(2400); // the estimate itself is kept
    }
  });
});

describe("Run details with the run's own counts", () => {
  beforeEach(() => {
    resetStores();
    mockApi();
    server.use(
      ...agentsHandlers({ live: liveBody([run({ run_id: DETAIL_RUN_ID, status: "idle", pill: "idle" })]) }),
    );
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

  it("says the share and the counts once, on the status line; the pill keeps the ring", async () => {
    const head = await openDetail(runDetailBody({ run: { ...idle, eta: OVER }, children: [] }));
    expect(head.querySelector("[data-run-eta]")).toHaveTextContent(
      /^· 94% · 5,200 of 5,500 · 3 failed · 8 min over · \+20%$/,
    );
    const ring = head.querySelector("[data-tone]");
    expect(ring).toHaveTextContent(/^Waiting on tests$/);
    expect(ring).toHaveAttribute("data-ring-basis", "count");
    expect(head.querySelector("[data-run-eta]")?.getAttribute("title")).toContain("tests finished, 3 failed");
  });

  it("leaves the failed count out at 0", async () => {
    const head = await openDetail(runDetailBody({ run: { ...idle, eta: COUNTED }, children: [] }));
    expect(head.querySelector("[data-run-eta]")).toHaveTextContent(/^· 62% · 3,410 of 5,500 · ~12 min left$/);
  });
});
