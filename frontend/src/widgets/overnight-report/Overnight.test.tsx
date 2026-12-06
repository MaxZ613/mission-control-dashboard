import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { LaunchItem } from "@/api/agents";
import type { TestHealth } from "@/api/schemas";
import { useEditStore } from "@/layout/edit/store";
import { AGENTS_LAYOUT_ID, PRESETS } from "@/layout/presets";
import { useLayoutStore } from "@/layout/store";
import { BANNED_WORDS, findIn } from "@/loops/scan";
import { FIXTURE_ROWS, loopsHandlers, must } from "@/loops/testing";
import { mockApi, mockLayouts, resetStores } from "@/shell/test-utils";
import {
  AGENTS_BASE,
  agentsHandlers,
  attentionBody,
  LAUNCH_REPO,
  launchesBody,
  launchItem,
  signedJson,
} from "@/test/agents";
import { server } from "@/test/server";
import { PANEL_MATRIX, privateLeaks, renderWidget, TEST_NOW } from "../test-utils";
import { renderCard } from "../quick-launch/testCard";
import type { WidgetProps } from "../types";
import def from "./index";
import {
  HOUR_OPTIONS,
  hourOf,
  jobSentence,
  launchSentence,
  loopSentence,
  overnightSettingsSchema,
  ranSince,
  resultOf,
  sinceLabel,
  sinceMs,
  tallyLoops,
  tallyTests,
  testSentence,
  waitingSentence,
  type Tally,
} from "./night";
import { OpenAgentsPageContext } from "./openPage";
import { revealInScroller } from "./Overnight";
import {
  clockText,
  costText,
  GROUP_ORDER,
  GROUP_TITLES,
  groupRows,
  headlineText,
  nowRows,
  RESULT_GROUP,
  RESULT_TONE,
  testRows,
  waitingText,
} from "./groups";

/* C8: the overnight report: a busy night, a quiet one, the chosen hour, where each line goes, and privacy. */

const BASE = "http://127.0.0.1:8000";
const SINCE = sinceMs(TEST_NOW, 18);
const HOUR = 3_600_000;
const iso = (ms: number) => new Date(ms).toISOString();

let n = 0;
function launch(overrides: Partial<LaunchItem> & Record<string, unknown>): Record<string, unknown> {
  n += 1;
  return {
    ...launchItem({ launch_id: `1b2c3d4e-0000-4000-8000-${String(n).padStart(12, "0")}` }),
    ...overrides,
  };
}

const ended = (
  startMs: number,
  outcome: string,
  endReason: LaunchItem["end_reason"] = "completed",
): Partial<LaunchItem> => ({
  status: "ended" as const,
  started_at: iso(startMs),
  ended_at: iso(startMs + HOUR / 2),
  outcome,
  end_reason: endReason,
});

const soakJob = (passed: boolean) => ({
  id: "soak",
  env: "real",
  where: "export",
  params: { minutes: 30 },
  summary: { passed },
  summary_state: "ok",
  limit_s: 35 * 60, // 5.3 E2b item 4: the job's own limit, served beside its facts (its minutes plus 5)
});

function busyLaunches() {
  return [
    launch(ended(SINCE + HOUR, "success")),
    launch(ended(SINCE + 2 * HOUR, "fail")),
    launch({ status: "running", started_at: iso(SINCE - 3 * HOUR), ended_at: null }), // still going: it counts
    launch(ended(SINCE - 5 * HOUR, "success")), // over before the hour: left out
    launch({ ...ended(SINCE + 3 * HOUR, "success"), kind: "script", job: soakJob(true) }),
    launch({ ...ended(SINCE + 4 * HOUR, "fail"), kind: "script", job: soakJob(false) }),
  ];
}

function testHealth(): TestHealth {
  const run = (startMs: number, failed: number) => ({
    started_at: iso(startMs),
    finished_at: iso(startMs + 60_000),
    duration_s: 60,
    passed: 10,
    failed,
    errors: 0,
    skipped: 0,
    exit: failed > 0 ? 1 : 0,
    cut_short: false,
  });
  const suite = (startMs: number, failed: number) => ({
    last: run(startMs, failed),
    runs_7d: 3,
    cut_short_7d: 0,
    flaky: [],
    running: null,
  });
  return {
    projects: [
      {
        id: "p1",
        name: "DemoProject Orion",
        suites: {
          pytest: suite(SINCE + HOUR, 0),
          vitest: suite(SINCE + 2 * HOUR, 2),
          playwright: suite(SINCE - 2 * HOUR, 0),
        },
        recorded: true,
        present: true,
        bad_lines: 0,
        error: null,
      },
    ],
    available: true,
    reason: null,
    generated_at: iso(TEST_NOW),
  };
}

function busyNight() {
  server.use(
    ...agentsHandlers({ launches: launchesBody({ launches: busyLaunches() as unknown as LaunchItem[] }) }),
    ...loopsHandlers({ rows: FIXTURE_ROWS }),
    http.get(`${BASE}/api/test-health`, () => HttpResponse.json(testHealth())),
  );
}

const attention = (count: number) => ({ state: "ok" as const, data: attentionBody([], { count }) });
// wi-h2 fix round: the sentence list sits in a last fold, "In words", closed by default; open it first
const report = () => {
  const words = screen.queryByRole("button", { name: "In words" });
  if (words?.getAttribute("aria-expanded") === "false") fireEvent.click(words);
  return screen.getByRole("list", { name: "Overnight report" });
};
const RUNNING = FIXTURE_ROWS.filter((r) => r.status !== "stopped");
const WAITING = FIXTURE_ROWS.filter((r) => r.pending_version !== null);

beforeEach(() => {
  resetStores();
  mockApi();
  mockLayouts();
  server.use(http.get(`${BASE}/api/widget-settings`, () => Response.json({ settings: {}, defaults: {} })));
});

describe("overnight report: Panel states × privacy levels", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", async (state, privacy) => {
    busyNight();
    renderWidget(
      def,
      {
        state,
        data: attention(2).data,
        error: state === "unavailable" ? "unreachable" : undefined,
      },
      privacy,
    );
    const panel = screen.getByRole("region", { name: "Overnight report" });
    if (state === "loading") {
      expect(panel).toHaveAttribute("aria-busy", "true");
      return;
    }
    if (state === "unavailable") {
      expect(screen.queryByRole("list", { name: "Overnight report" })).not.toBeInTheDocument();
      return;
    }
    expect(await within(report()).findByText(/^Launches: 3 ran/)).toBeInTheDocument();
    await within(report()).findByText(/^Test runs: 2 suites/);
    await within(report()).findByText(/^Loops right now: \d/);
    // counts and fixed words only: no loop goal, repo, project or job title at any level
    const goals = FIXTURE_ROWS.flatMap((r) => (r.goal === null ? [] : [r.goal]));
    // (wi-h2 fix round) saved-job titles are the committed templates' fixed labels, shown at every level on the pad and
    // in the jobs dialogs, so the overnight rows may show them too: "Real-agent soak" is no longer banned here
    expect(privateLeaks([...goals, "Orion", "DemoProject Orion"])).toEqual([]);
    expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
  });
});

describe("overnight report: what it says", () => {
  it("a busy night with failures and a waiting card", async () => {
    busyNight();
    renderCard(def, attention(2), "off", { settings: { since_hour: "18" } });
    expect(screen.getByText("Since 18:00 yesterday")).toBeInTheDocument();
    const list = report();
    expect(
      await within(list).findByText("Launches: 3 ran (1 finished, 1 failed, 1 still running)."),
    ).toBeInTheDocument();
    expect(within(list).getByText("Saved jobs: 2 ran (1 passed, 1 failed).")).toBeInTheDocument();
    // a loop mid-try has not finished the try under way
    const tries = RUNNING.reduce((sum, r) => sum + r.iteration - (r.trying_version === null ? 0 : 1), 0);
    expect(
      await within(list).findByText(
        `Loops right now: ${String(RUNNING.length)} running, ${String(tries)} tries done; ${String(WAITING.length)} loops wait for your OK.`,
      ),
    ).toBeInTheDocument();
    expect(await within(list).findByText("Test runs: 2 suites (1 passed, 1 failed).")).toBeInTheDocument();
    expect(within(list).getByText("Waiting on you: 2 in Needs you.")).toBeInTheDocument();
  });

  it("a quiet night", async () => {
    server.use(
      http.get(`${BASE}/api/test-health`, () =>
        HttpResponse.json({ ...testHealth(), projects: [] } satisfies TestHealth),
      ),
    );
    renderCard(def, attention(0), "off");
    const list = report();
    expect(await within(list).findByText("Launches: none ran.")).toBeInTheDocument();
    expect(within(list).getByText("Saved jobs: none ran.")).toBeInTheDocument();
    expect(await within(list).findByText("Loops right now: none running.")).toBeInTheDocument();
    expect(await within(list).findByText("Test runs: none since then.")).toBeInTheDocument();
    expect(within(list).getByText("Nothing waits on you.")).toBeInTheDocument();
  });

  it("the chosen hour moves the start: 22:00 drops what ran before it", async () => {
    busyNight();
    const since = sinceMs(TEST_NOW, 22);
    expect(since).toBe(SINCE + 4 * HOUR); // the same evening as 18:00 (the test clock is at least 6 hours later)
    renderCard(def, attention(0), "off", { settings: { since_hour: "22" } });
    expect(screen.getByText("Since 22:00 yesterday")).toBeInTheDocument();
    // from 22:00 the launch still running and the job run that started at 22:00 count; the rest ended by 21:30
    expect(await within(report()).findByText("Launches: 1 ran (1 still running).")).toBeInTheDocument();
    expect(within(report()).getByText("Saved jobs: 1 ran (1 failed).")).toBeInTheDocument();
  });

  it("reads that fail say so, line by line", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/launches`, ({ request }) =>
        signedJson(request, { detail: { error: "collector down", message: "down" } }, 503),
      ),
      http.get(`${AGENTS_BASE}/api/agents/loops`, ({ request }) =>
        signedJson(request, { detail: { error: "not found", message: "no route" } }, 404),
      ),
      http.get(`${BASE}/api/test-health`, () =>
        HttpResponse.json({ detail: { error: "boom" } }, { status: 500 }),
      ),
    );
    renderCard(def, attention(1), "off");
    expect(await screen.findByText("Launches: not available right now.")).toBeInTheDocument();
    expect(screen.getByText("Saved jobs: not available right now.")).toBeInTheDocument();
    expect(await screen.findByText("Loops: not available right now.")).toBeInTheDocument();
    expect(await screen.findByText("Test runs: not available right now.")).toBeInTheDocument();
  });

  it("the settings: one select of 24 hours, 18:00 by default", async () => {
    const user = userEvent.setup();
    renderCard(def, attention(0), "off", { settings: { since_hour: "18" } });
    await user.click(screen.getByRole("button", { name: "Overnight report settings" }));
    const dialog = await screen.findByRole("dialog", { name: "Overnight report settings" });
    const select = await within(dialog).findByRole("combobox", { name: "Start the report at" });
    expect(select).toHaveValue("18");
    expect(within(select).getAllByRole("option")).toHaveLength(24);
    // the setting lives on the card only (no type-level model): no "Set as default"
    expect(
      within(dialog).queryByRole("checkbox", { name: "Set as default for new cards" }),
    ).not.toBeInTheDocument();
    expect(HOUR_OPTIONS[6]).toEqual({ value: "6", label: "06:00 yesterday" });
    expect(overnightSettingsSchema.parse(undefined)).toEqual({ since_hour: "18" });
    expect(overnightSettingsSchema.safeParse({ since_hour: "24" }).success).toBe(false);
    expect(hourOf({ since_hour: "7" })).toBe(7);
    expect(hourOf({ since_hour: "nope" })).toBe(18);
    expect(hourOf(null)).toBe(18);
  });
});

describe("overnight report: each line opens its page", () => {
  it("off the Agents layout: the agents lines open the Agents grid; the test line the layout with the test card", async () => {
    const user = userEvent.setup();
    busyNight();
    renderCard(def, attention(2), "off", { layoutId: "overview" });
    const launchesLine = await within(report()).findByRole("button", { name: /^Launches: 3 ran/ });
    expect(launchesLine).toHaveAttribute("title", "Opens the Agents grid layout");
    await user.click(launchesLine);
    expect(useLayoutStore.getState().activeId).toBe(AGENTS_LAYOUT_ID);
    const testsLayout = PRESETS.find((l) => l.items.some((i) => i.widget === "tests"));
    // (wi-h2 fix round) a preset holds the test card: no silent skip
    if (testsLayout === undefined) throw new Error("no preset holds the Build and test health card");
    await user.click(await within(report()).findByRole("button", { name: /^Test runs:/ }));
    expect(useLayoutStore.getState().activeId).toBe(testsLayout.id);
  });

  it("with the shell's opener, the agents lines open the Agents page", async () => {
    const user = userEvent.setup();
    const openPage = vi.fn();
    busyNight();
    renderCardInOpener(openPage);
    const waitingLine = await within(report()).findByRole("button", { name: /^Waiting on you/ });
    expect(waitingLine).toHaveAttribute("title", "Opens the Agents page");
    await user.click(waitingLine);
    expect(openPage).toHaveBeenCalledTimes(1);
    expect(useLayoutStore.getState().activeId).toBe("overview");
  });

  it("on the Agents layout itself, or while a layout is edited, the lines are plain text", async () => {
    busyNight();
    renderCard(def, attention(2), "off", { layoutId: AGENTS_LAYOUT_ID });
    await within(report()).findByText(/^Launches: 3 ran/);
    expect(within(report()).queryByRole("button", { name: /^Launches/ })).not.toBeInTheDocument();
    act(() => {
      useEditStore.setState({ editing: true });
    });
    await waitFor(() => {
      expect(within(report()).queryAllByRole("button")).toEqual([]);
    });
    act(() => {
      useEditStore.setState({ editing: false });
    });
  });
});

/** The overnight card inside an `OpenAgentsPageContext`, as the shell would provide it. */
function renderCardInOpener(openPage: () => void) {
  const Wrapped = {
    ...def,
    Component: (props: WidgetProps) => (
      <OpenAgentsPageContext value={openPage}>
        <def.Component {...props} />
      </OpenAgentsPageContext>
    ),
  };
  return renderCard(Wrapped, attention(2), "off", { layoutId: "overview" });
}

describe("overnight report: the rules", () => {
  const item = (o: Partial<LaunchItem>) => ({ ...launchItem(), ...o });

  it("how a launch went", () => {
    expect(resultOf(item({ status: "running" }))).toBe("running");
    expect(resultOf(item({ status: "ended", kind: "script", checks_passed: true, outcome: "fail" }))).toBe(
      "passed",
    );
    expect(resultOf(item({ status: "ended", kind: "script", checks_passed: false }))).toBe("failed");
    expect(resultOf(item({ status: "ended", outcome: "fail" }))).toBe("failed");
    expect(resultOf(item({ status: "ended", outcome: null, end_reason: "lost" }))).toBe("failed");
    expect(resultOf(item({ status: "ended", outcome: null, end_reason: "error" }))).toBe("failed");
    expect(resultOf(item({ status: "ended", outcome: "cancelled", end_reason: "stopped" }))).toBe("stopped");
    expect(resultOf(item({ status: "ended", outcome: null, end_reason: "limit" }))).toBe("stopped");
    // the same result gets the same word on both lines: a checks or job run "passed", an agent run "finished"
    expect(resultOf(item({ status: "ended", outcome: "success", end_reason: "completed" }))).toBe("finished");
    expect(resultOf(item({ status: "ended", kind: "script", checks_passed: null, outcome: "success" }))).toBe(
      "passed",
    );
    expect(resultOf(item({ status: "ended", outcome: "unknown", end_reason: "completed" }))).toBe("other");
  });

  it("ran since: started or ended in the window, or still going", () => {
    const old = { status: "ended" as const, started_at: iso(SINCE - 2 * HOUR), ended_at: iso(SINCE - HOUR) };
    expect(ranSince(old, SINCE)).toBe(false);
    expect(ranSince({ ...old, ended_at: iso(SINCE + 1) }, SINCE)).toBe(true);
    expect(ranSince({ ...old, started_at: null, ended_at: null }, SINCE)).toBe(false);
    expect(ranSince({ ...old, status: "stopping" }, SINCE)).toBe(true);
  });

  it("the start is the latest hour:00 at least 6 hours ago, local time (18:00 at 20:00 and at 00:30)", () => {
    // local wall-clock times, so the test reads the same in any time zone
    const local = (d: number, h: number, m = 0) => new Date(2026, 10, d, h, m).getTime();
    expect(sinceMs(local(23, 20), 18)).toBe(local(22, 18)); // today's 18:00 is only 2 hours ago
    expect(sinceMs(local(23, 0, 30), 18)).toBe(local(22, 18));
    expect(sinceMs(local(24, 0, 0), 18)).toBe(local(23, 18)); // exactly 6 hours: it counts
    expect(sinceLabel(local(23, 20), local(22, 18))).toBe("18:00 yesterday");
    expect(sinceLabel(local(23, 0, 30), local(22, 18))).toBe("18:00 yesterday");
    // an early hour can be today, a late one two days back
    expect(sinceMs(local(23, 9), 2)).toBe(local(23, 2));
    expect(sinceLabel(local(23, 9), local(23, 2))).toBe("02:00 today");
    expect(sinceMs(local(23, 4), 23)).toBe(local(21, 23));
    expect(sinceLabel(local(23, 4), local(21, 23))).toBe("23:00 two days ago");
  });

  it("a test suite still running counts from when it started, to the second", () => {
    const at = (ms: number) => new Date(ms).toISOString();
    const last = testHealth().projects[0]?.suites.pytest?.last;
    if (last === undefined || last === null) throw new Error("fixture");
    const health = (runningMs: number): TestHealth => ({
      ...testHealth(),
      projects: [
        {
          id: "p1",
          name: "DemoProject Orion",
          suites: {
            pytest: {
              last: { ...last, started_at: at(SINCE - HOUR) },
              runs_7d: 1,
              cut_short_7d: 0,
              flaky: [],
              running: { started_at: at(runningMs) },
            },
            vitest: null,
            playwright: null,
          },
          recorded: true,
          present: true,
          bad_lines: 0,
          error: null,
        },
      ],
    });
    expect(tallyTests(health(SINCE), SINCE)).toEqual({
      total: 1,
      passed: 0,
      failed: 0,
      cutShort: 0,
      running: 1,
    });
    expect(tallyTests(health(SINCE - 1000), SINCE).total).toBe(0);
  });

  it("the sentences count in words a person reads", () => {
    const tally = (o: Partial<Tally>): Tally => ({
      running: 0,
      passed: 0,
      finished: 0,
      failed: 0,
      stopped: 0,
      other: 0,
      total: 0,
      ...o,
    });
    expect(launchSentence(tally({ total: 2, stopped: 1, other: 1 }))).toBe(
      "Launches: 2 ran (1 stopped, 1 ended another way).",
    );
    expect(jobSentence(tally({ total: 1, running: 1 }))).toBe("Saved jobs: 1 ran (1 still running).");
    expect(launchSentence(tally({ total: 2, passed: 1, finished: 1 }))).toBe(
      "Launches: 2 ran (1 passed, 1 finished).",
    );
    expect(jobSentence(tally({ total: 2, passed: 1, finished: 1 }))).toBe(
      "Saved jobs: 2 ran (1 passed, 1 finished).",
    );
    expect(loopSentence({ running: 1, tries: 1, waiting: 1 })).toBe(
      "Loops right now: 1 running, 1 try done; 1 loop waits for your OK.",
    );
    expect(loopSentence({ running: 0, tries: 0, waiting: 2 })).toBe(
      "Loops right now: none running; 2 loops wait for your OK.",
    );
    expect(testSentence({ total: 3, passed: 0, failed: 0, cutShort: 2, running: 1 })).toBe(
      "Test runs: 3 suites (2 cut short, 1 still running).",
    );
    expect(waitingSentence(1)).toBe("Waiting on you: 1 in Needs you.");
    expect(tallyLoops([])).toEqual({ running: 0, tries: 0, waiting: 0 });
    expect(waitingSentence(0)).toBe("Nothing waits on you.");
  });

  it("tries done: a try under way is not counted as done", () => {
    const base = must(RUNNING[0]);
    const between = { ...base, iteration: 3, trying_version: null, pending_version: null };
    const midTry = { ...base, iteration: 3, trying_version: 4, pending_version: null };
    const firstTry = { ...base, iteration: 1, trying_version: 1, pending_version: null };
    expect(tallyLoops([between]).tries).toBe(3);
    expect(tallyLoops([midTry]).tries).toBe(2);
    expect(tallyLoops([firstTry]).tries).toBe(0);
    expect(tallyLoops([between, midTry, firstTry])).toEqual({ running: 3, tries: 5, waiting: 0 });
  });
});

/* wi-h2: a headline, then the runs grouped (Failed, Waiting on you, Running, Done), each a fold of one-line rows. */

// the group folds (the settings gear, a dialog trigger, also has aria-expanded)
const folds = () =>
  screen
    .getAllByRole("button")
    .filter((b) => b.hasAttribute("aria-expanded") && !b.hasAttribute("aria-haspopup"));
const fold = (title: string) => screen.getByRole("button", { name: new RegExp(`^${title} \\d+$`) });
/** A group's list of rows (shown or folded away), found through its fold's aria-controls. */
const groupList = (title: string): HTMLElement => {
  const list = document.getElementById(fold(title).getAttribute("aria-controls") ?? "");
  if (list === null) throw new Error(`no rows for ${title}`);
  return list;
};

/** Waits until the launches, the loops and the test runs are read (each sentence says so). */
async function allRead() {
  await within(report()).findByText(/^Launches: (\d|none)/);
  await within(report()).findByText(/^Loops right now: /);
  await within(report()).findByText(/^Test runs: (\d|none)/);
}

describe("overnight report: groups and headline (wi-h2)", () => {
  it("the headline counts a mixed night, with the launches' cost", async () => {
    busyNight();
    renderCard(def, attention(2), "off");
    await allRead();
    const waiting = 2 + WAITING.length;
    // 5 launches (3 agent, 2 saved jobs) and 2 test suites since 18:00: 3 done, 3 failed, 1 running; 5 × $0.42
    // the runs, their cost, then (set apart: not a run) what waits on you
    expect(await screen.findByText(/^7 runs · 3 done/)).toHaveTextContent(
      `7 runs · 3 done · 3 failed · 1 running · $2.10 — ${String(waiting)} waiting on you`,
    );
  });

  it("the groups come in order, problems first, and an empty one is not shown", async () => {
    busyNight();
    renderCard(def, attention(2), "off");
    await allRead();
    await within(report()).findByText(/^Test runs: 2 suites/);
    await within(report()).findByText(/^Loops right now: \d/);
    const names = [
      "Failed 3",
      `Waiting on you ${String(2 + WAITING.length)}`,
      "Running 1",
      "Done 3",
      "In words",
    ];
    // the folds, in this order and no other (each found by its accessible name)
    expect(names.map((name) => screen.getByRole("button", { name }))).toEqual(folds());
    expect(GROUP_ORDER.map((g) => GROUP_TITLES[g])).toEqual(["Failed", "Waiting on you", "Running", "Done"]);
    // only finished runs, nothing waiting, no loops: one group
    const onlyDone = groupRows([
      ...nowRows(0, { running: 0, tries: 0, waiting: 0 }),
      {
        key: "a",
        at: SINCE,
        name: "smoke",
        status: "finished",
        tone: "ok",
        group: "done",
        target: "agents",
        run: true,
        count: 1,
      },
    ]);
    expect(onlyDone.map((g) => g.title)).toEqual(["Done"]);
  });

  it("a quiet night: no groups, and a headline that says so", async () => {
    server.use(
      http.get(`${BASE}/api/test-health`, () =>
        HttpResponse.json({ ...testHealth(), projects: [] } satisfies TestHealth),
      ),
      ...loopsHandlers({ rows: [] }),
    );
    renderCard(def, attention(0), "off");
    await allRead();
    expect(await screen.findByText("No runs")).toBeInTheDocument();
    await within(report()).findByText("Loops right now: none running.");
    // no group: the only fold is the sentences'
    expect(folds()).toEqual([screen.getByRole("button", { name: "In words" })]);
  });

  it("a row: its time (mono), its fixed name and its status pill, newest first", async () => {
    busyNight();
    renderCard(def, attention(2), "off");
    await allRead();
    const failed = await within(groupList("Failed")).findAllByRole("listitem");
    const read = (li: HTMLElement) => [...li.children].map((c) => c.textContent);
    expect(failed.map(read)).toEqual([
      [clockText(SINCE + 4 * HOUR), "soak", "failed"],
      [clockText(SINCE + 2 * HOUR), "smoke", "failed"],
      [clockText(SINCE + 2 * HOUR), "Vitest tests", "failed"],
    ]);
    expect(clockText(SINCE)).toMatch(/^\d\d:00$/);
    expect(clockText(null)).toBe("now");
    expect(failed[0]?.firstElementChild).toHaveClass("mono");
    const waiting = within(groupList("Waiting on you")).getAllByRole("listitem", { hidden: true });
    expect(waiting.map(read)).toEqual([
      ["now", "Needs you", "2 waiting"],
      ["now", "Loops", `${String(WAITING.length)} waiting for your OK`],
    ]);
  });

  it("the folds: Failed and Waiting on you open, the others closed; a click and the keyboard toggle them", async () => {
    const user = userEvent.setup();
    busyNight();
    renderCard(def, attention(2), "off");
    // the sentences' fold starts closed (allRead opens it through report())
    expect(screen.getByRole("button", { name: "In words" })).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("list", { name: "Overnight report" })).not.toBeInTheDocument();
    await allRead();
    await within(groupList("Failed")).findAllByRole("listitem");
    expect(fold("Failed")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("list", { name: "Failed" })).toBeVisible();
    expect(fold("Waiting on you")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("list", { name: "Waiting on you" })).toBeVisible();
    for (const title of ["Running", "Done"]) {
      expect(fold(title)).toHaveAttribute("aria-expanded", "false");
      expect(screen.queryByRole("list", { name: title })).not.toBeInTheDocument(); // hidden
      expect(groupList(title)).not.toBeVisible();
    }
    expect(fold("Done")).toHaveAttribute("aria-controls", groupList("Done").id);
    await user.click(fold("Done"));
    expect(fold("Done")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("list", { name: "Done" })).toBeVisible();
    fold("Running").focus();
    await user.keyboard("{Enter}");
    expect(fold("Running")).toHaveAttribute("aria-expanded", "true");
    await user.keyboard(" ");
    expect(fold("Running")).toHaveAttribute("aria-expanded", "false");
    fold("Failed").focus();
    await user.keyboard(" ");
    expect(fold("Failed")).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("list", { name: "Failed" })).not.toBeInTheDocument();
  });

  it("every sentence is still on the card, in the last fold", async () => {
    busyNight();
    renderCard(def, attention(2), "off");
    await allRead();
    const list = report();
    await within(list).findByText("Launches: 3 ran (1 finished, 1 failed, 1 still running).");
    await within(list).findByText("Test runs: 2 suites (1 passed, 1 failed).");
    await within(list).findByText(/^Loops right now: \d+ running/);
    expect(within(list).getByText("Saved jobs: 2 ran (1 passed, 1 failed).")).toBeVisible();
    expect(within(list).getByText("Waiting on you: 2 in Needs you.")).toBeVisible();
    expect(within(list).getAllByRole("listitem")).toHaveLength(5);
  });

  it("rows open their page: a launch the Agents grid, a test suite the layout with the test card", async () => {
    const user = userEvent.setup();
    busyNight();
    renderCard(def, attention(2), "off", { layoutId: "overview" });
    await allRead();
    const failed = groupList("Failed");
    const soak = await within(failed).findByRole("button", { name: "soak" });
    expect(soak).toHaveAttribute("title", "Opens the Agents grid layout");
    const testsLayout = PRESETS.find((l) => l.items.some((i) => i.widget === "tests"));
    const vitest = within(failed).getByRole("button", { name: "Vitest tests" });
    expect(vitest).toHaveAttribute("title", "Opens the layout with the Build and test health card");
    await user.click(soak);
    expect(useLayoutStore.getState().activeId).toBe(AGENTS_LAYOUT_ID);
    if (testsLayout === undefined) throw new Error("no preset holds the Build and test health card");
    await user.click(within(groupList("Failed")).getByRole("button", { name: "Vitest tests" }));
    expect(useLayoutStore.getState().activeId).toBe(testsLayout.id);
  });

  it("on the Agents layout the launch rows are plain text (a test row still opens the test layout)", async () => {
    busyNight();
    renderCard(def, attention(2), "off", { layoutId: AGENTS_LAYOUT_ID });
    await allRead();
    const failed = await within(groupList("Failed")).findAllByRole("listitem");
    expect(failed.length).toBeGreaterThan(0);
    expect(within(groupList("Failed")).queryByRole("button", { name: "soak" })).not.toBeInTheDocument();
    expect(within(groupList("Failed")).queryByRole("button", { name: "smoke" })).not.toBeInTheDocument();
    expect(within(groupList("Failed")).getByText("soak")).toBeInTheDocument();
    expect(within(groupList("Failed")).getByRole("button", { name: "Vitest tests" })).toBeInTheDocument();
  });

  it.each(["off", "semi", "full"] as const)(
    "privacy %s: the same rows and fixed titles; the cost is hidden at full only",
    async (privacy) => {
      busyNight();
      renderCard(def, attention(2), privacy, { layoutId: "overview" });
      await allRead();
      const soak = await within(groupList("Failed")).findByRole("button", { name: "soak" });
      expect(soak).toHaveAttribute("title", "Opens the Agents grid layout");
      await within(report()).findByText(/^Test runs: 2 suites/);
      await within(report()).findByText(/^Loops right now: \d/);
      const goals = FIXTURE_ROWS.flatMap((r) => (r.goal === null ? [] : [r.goal]));
      expect(privateLeaks([...goals, "Orion", "DemoProject Orion", "Real-agent soak"])).toEqual([]);
      if (privacy === "full") {
        expect(privateLeaks(["$2.10"])).toEqual([]);
        expect(screen.getByText(/^7 runs · 3 done · 3 failed/)).toContainElement(
          screen.getByRole("img", { name: "hidden" }),
        );
      } else
        expect(screen.getByText(/^7 runs · 3 done/)).toHaveTextContent(/· \$2\.10 — \d+ waiting on you$/);
    },
  );

  it("the headline and cost words", () => {
    const h = { runs: 1, done: 0, failed: 1, running: 0, waiting: 0, costUsd: null };
    expect(headlineText(h)).toBe("1 run · 1 failed");
    expect(headlineText({ ...h, runs: 0, failed: 0, waiting: 1 })).toBe("No runs");
    expect(waitingText({ ...h, waiting: 1 })).toBe("1 waiting on you");
    expect(waitingText(h)).toBe("");
    expect(costText(0.004)).toBe("<$0.01");
    expect(costText(0)).toBe("$0.00");
    expect(costText(1.5)).toBe("$1.50");
  });
});

/* wi-h2 fix round (second review). */

describe("overnight report: fix round (wi-h2)", () => {
  it("a saved job's row shows its title once the jobs are read (the id before)", async () => {
    const launches = busyLaunches() as unknown as LaunchItem[];
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          launches,
          settings: { repos: [{ id: LAUNCH_REPO, name: "Mission Control", path: null }] },
        }),
      }),
      ...loopsHandlers({ rows: FIXTURE_ROWS }),
      http.get(`${BASE}/api/test-health`, () => HttpResponse.json(testHealth())),
      http.post(`${AGENTS_BASE}/api/agents/launch/options`, ({ request }) =>
        signedJson(request, {
          ok: true,
          templates: [],
          briefs: null,
          base_commit: "0123456789abcdef0123" + "456789abcdef01234567",
          template_commit: "0123456789abcdef0123" + "456789abcdef01234567",
          settings_approved: true,
          jobs: [
            {
              id: "soak",
              title: "Real-agent soak",
              version: "5".repeat(64),
              env: "real",
              where: "export",
              params: [{ name: "minutes", type: "int", min: 1, max: 110, default: 60 }],
            },
          ],
        }),
      ),
    );
    renderCard(def, attention(2), "off");
    await allRead();
    expect(await within(groupList("Failed")).findByText("Real-agent soak")).toBeInTheDocument();
    expect(within(groupList("Failed")).queryByText("soak")).not.toBeInTheDocument();
  });

  it("suites that would read the same merge into one row with their count (no project name)", () => {
    const one = testHealth().projects[0];
    if (one === undefined) throw new Error("fixture");
    const health: TestHealth = { ...testHealth(), projects: [one, { ...one, id: "p2", name: "Another" }] };
    const rows = testRows(health, SINCE);
    expect(rows.map((r) => [r.name, r.status, r.count])).toEqual([
      ["pytest tests ×2", "passed", 2],
      ["Vitest tests ×2", "failed", 2],
    ]);
    expect(rows[1]?.at).toBe(SINCE + 2 * HOUR);
  });

  it.each([
    ["running", "running", "muted"],
    ["passed", "done", "ok"],
    ["finished", "done", "ok"],
    ["failed", "failed", "bad"],
    // a stop is the user's choice (or their limit), not a failure: Done, with an amber pill
    ["stopped", "done", "warn"],
    ["other", "done", "muted"],
  ] as const)("result %s goes to %s with a %s pill", (result, group, tone) => {
    expect(RESULT_GROUP[result]).toBe(group);
    expect(RESULT_TONE[result]).toBe(tone);
  });

  it("every result has a group and a tone", () => {
    expect(Object.keys(RESULT_GROUP).sort()).toEqual(
      ["failed", "finished", "other", "passed", "running", "stopped"].sort(),
    );
    expect(Object.keys(RESULT_TONE).sort()).toEqual(Object.keys(RESULT_GROUP).sort());
  });

  it("the headline while the launches are read, and when they can't be", async () => {
    server.use(http.get(`${AGENTS_BASE}/api/agents/launches`, () => new Promise<never>(() => undefined)));
    renderCard(def, attention(0), "off");
    expect(await screen.findByText("Reading the runs…")).toBeInTheDocument();
  });

  it("the headline when the launches can't be read", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/launches`, ({ request }) =>
        signedJson(request, { detail: { error: "collector down", message: "down" } }, 503),
      ),
    );
    renderCard(def, attention(0), "off");
    expect(await screen.findByText("Runs: not available right now.")).toBeInTheDocument();
  });

  it("no cost in the data: no '· $' in the headline", async () => {
    const launches = (busyLaunches() as unknown as LaunchItem[]).map((l) => ({ ...l, cost_usd: null }));
    server.use(
      ...agentsHandlers({ launches: launchesBody({ launches }) }),
      ...loopsHandlers({ rows: [] }),
      http.get(`${BASE}/api/test-health`, () => HttpResponse.json(testHealth())),
    );
    renderCard(def, attention(0), "off");
    await allRead();
    const headline = screen.getByText(/^7 runs · 3 done/);
    expect(headline).toHaveTextContent("7 runs · 3 done · 3 failed · 1 running");
    expect(headline.textContent).not.toContain("· $");
  });

  it("an opened fold scrolls only the card body (the nearest scroller), never the page", () => {
    const body = document.createElement("div");
    body.style.overflowY = "auto";
    const inner = document.createElement("section");
    body.append(inner);
    document.body.append(body);
    Object.defineProperty(body, "scrollHeight", { value: 600 });
    Object.defineProperty(body, "clientHeight", { value: 300 });
    const rect = (top: number, bottom: number) => ({ top, bottom }) as DOMRect;
    body.getBoundingClientRect = () => rect(100, 400);
    inner.getBoundingClientRect = () => rect(350, 500);
    revealInScroller(inner);
    expect(body.scrollTop).toBe(100); // its bottom (500) brought to the body's bottom (400)
    inner.getBoundingClientRect = () => rect(40, 90);
    body.scrollTop = 100;
    revealInScroller(inner);
    expect(body.scrollTop).toBe(40); // above the top: up by 60
    const before = window.scrollY;
    body.style.overflowY = "visible"; // not a scroller: nothing scrolls
    revealInScroller(inner);
    expect(body.scrollTop).toBe(40);
    expect(window.scrollY).toBe(before);
    body.remove();
  });
});
