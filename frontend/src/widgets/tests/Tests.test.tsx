import * as RadixTooltip from "@radix-ui/react-tooltip";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createQueryClient, DataProvider } from "@/api/DataProvider";
import { TEST_ERRORS, testHealthSchema, type TestHealth, type TestSuite } from "@/api/schemas";
import { createStream } from "@/api/stream";
import { POLLED } from "@/api/useSource";
import { useSettings } from "@/settings";
import { FakeEventSource } from "@/test/fake-event-source";
import { server } from "@/test/server";
import { TEST_API_BASE } from "@/test/setup";
import { PanelView } from "../Panel";
import { COPIED, COPY_LABEL, NOT_COPIED } from "../stages/CopySetupPrompt";
import { setupPrompt } from "../stages/setupPrompt";
import { makeSource, PANEL_MATRIX, privateLeaks, renderWidget, TEST_NOW } from "../test-utils";
import { countsText, formatDuration } from "./format";
import def from "./index";
import { noProjectsText, suiteStatus } from "./Tests";

// wi-k: an unset project's button reads the stage progress (the card's second source). By default it lists no project,
// so every button here asks for the record alone, as before; e2e and setupBoth.test.tsx cover "both".
beforeEach(() => {
  server.use(
    http.get(`${TEST_API_BASE}/api/stage-progress`, () =>
      HttpResponse.json({ projects: [], reason: null, generated_at: "2026-11-14T12:00:00Z" }),
    ),
  );
});

const NAMES = ["Secret Project Alpha", "Secret Project Beta", "Secret Project Gamma"];
const FLAKY = "tests/test_stream.py::test_reconnect_after_drop";
const ago = (seconds: number) => new Date(TEST_NOW - seconds * 1000).toISOString().replace(".000Z", "Z");

const run = (over: Partial<NonNullable<TestSuite["last"]>> = {}): NonNullable<TestSuite["last"]> => ({
  started_at: ago(12 * 60 + 312),
  finished_at: ago(12 * 60),
  duration_s: 312.4,
  passed: 413,
  failed: 0,
  errors: 0,
  skipped: 3,
  exit: 0,
  cut_short: false,
  ...over,
});
const suite = (over: Partial<TestSuite> = {}): TestSuite => ({
  last: run(),
  runs_7d: 3,
  cut_short_7d: 0,
  flaky: [],
  running: null,
  ...over,
});

const body: TestHealth = testHealthSchema.parse({
  projects: [
    {
      id: "h:1",
      name: NAMES[0],
      suites: {
        pytest: suite({ flaky: [FLAKY] }),
        vitest: suite({ last: run({ passed: 1995, duration_s: 61.8, finished_at: ago(40 * 60) }) }),
        playwright: suite({ last: run({ passed: 64, duration_s: 420, finished_at: ago(3 * 3600) }) }),
      },
      recorded: true,
      present: true,
      bad_lines: 0,
      error: null,
    },
    {
      id: "h:2",
      name: NAMES[1],
      suites: {
        pytest: suite({
          last: run({ passed: 41, exit: 2, cut_short: true, duration_s: 19.6 }),
          cut_short_7d: 1,
        }),
        vitest: suite({ running: { started_at: ago(90) } }),
        playwright: suite({
          last: run({
            passed: 30,
            failed: 2,
            errors: 1,
            exit: 1,
            duration_s: 96.5,
            finished_at: ago(18 * 60),
          }),
        }),
      },
      recorded: true,
      present: true,
      bad_lines: 0,
      error: null,
    },
    {
      id: "h:3",
      name: NAMES[2],
      suites: { pytest: null, vitest: null, playwright: null },
      recorded: false,
      present: false,
      bad_lines: 0,
      error: null,
    },
  ],
  available: true,
  reason: null,
  generated_at: ago(5),
});

/** The project at `index` (by position, so it works while the names are masked). */
const project = (index: number) => {
  const list = screen.getByRole("list", { name: "Projects" });
  const item = within(list)
    .getAllByRole("listitem")
    .filter((li) => li.parentElement === list)[index];
  if (item === undefined) throw new Error(`no project ${String(index)}`);
  return item;
};
const suiteRow = (index: number, suiteName: string) => {
  const row = within(project(index))
    .getAllByRole("listitem")
    .find((li) => within(li).queryByText(suiteName) !== null);
  if (row === undefined) throw new Error(`no row ${suiteName}`);
  return row;
};

describe("tests: Panel states × privacy levels", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    renderWidget(
      def,
      { state, data: body, error: state === "unavailable" ? "unreachable" : undefined },
      privacy,
    );
    const panel = screen.getByRole("region", { name: "Build and test health" });
    if (state === "loading") {
      expect(panel).toHaveAttribute("aria-busy", "true");
      return;
    }
    if (state === "unavailable") {
      expect(screen.getByText("Not available yet")).toBeInTheDocument();
      return;
    }
    expect(screen.getByText("3 projects")).toBeInTheDocument();
    expect(within(project(0)).getAllByRole("img", { name: "passed" })).toHaveLength(3);
    // test ids and counts are code names and numbers: shown at every level
    expect(screen.getByRole("button", { name: "flaky: 1" })).toBeInTheDocument();
    expect(screen.getAllByText("413 passed")).toHaveLength(1);
    if (state === "stale") expect(screen.getByRole("button", { name: /^Stale/ })).toBeInTheDocument();
    if (privacy === "off") {
      for (const name of NAMES) expect(screen.getByText(name)).toBeInTheDocument();
    } else {
      expect(privateLeaks(NAMES)).toEqual([]);
      expect(screen.getAllByRole("img", { name: "hidden" })).toHaveLength(3);
    }
  });
});

describe("tests: a line per suite", () => {
  it("shows the status dot, the counts, the duration and how long ago", () => {
    renderWidget(def, { state: "ok", data: body });
    const pytestRow = suiteRow(0, "pytest");
    expect(within(pytestRow).getByRole("img", { name: "passed" })).toBeInTheDocument();
    expect(within(pytestRow).getByText("413 passed")).toBeInTheDocument();
    expect(within(pytestRow).getByText("5m 12s")).toBeInTheDocument();
    expect(within(pytestRow).getByText("12 min ago")).toBeInTheDocument();
    expect(within(suiteRow(0, "Playwright")).getByText("3 h ago")).toBeInTheDocument();

    const failed = suiteRow(1, "Playwright");
    expect(within(failed).getByRole("img", { name: "failed" })).toBeInTheDocument();
    expect(within(failed).getByText("30 passed · 2 failed · 1 error")).toBeInTheDocument();
    expect(within(failed).getByText("1m 36s")).toBeInTheDocument();

    const cut = suiteRow(1, "pytest");
    expect(within(cut).getByRole("img", { name: "cut short" })).toBeInTheDocument();
    expect(within(cut).getByText("cut short: 1 this week")).toBeInTheDocument();
    expect(within(cut).getByText("19s")).toBeInTheDocument();

    const running = suiteRow(1, "Vitest");
    expect(within(running).getByRole("img", { name: "running" })).toBeInTheDocument();
    expect(within(running).getByText("running · last: 413 passed")).toBeInTheDocument();
    expect(within(running).getByText("started 1 min ago")).toBeInTheDocument();
  });

  it("a project without a record says Not set up, then that no runs are recorded, the record file and the button (wi-f)", () => {
    renderWidget(def, { state: "ok", data: body });
    const empty = project(2);
    const lines = within(empty)
      .getAllByRole("paragraph")
      .map((p) => p.textContent);
    expect(lines).toEqual([
      "Not set up",
      "No test runs recorded yet",
      "Runs are recorded in .mc/test-runs.jsonl at the repo's root.",
    ]);
    expect(within(empty).getByText(".mc/test-runs.jsonl")).toBeInTheDocument();
    expect(within(empty).getByRole("button", { name: COPY_LABEL })).toBeInTheDocument();
  });

  it("an unreadable record and a start killed outright", () => {
    const first = body.projects[0];
    if (first === undefined) throw new Error("fixture");
    const killed = suite({
      last: {
        started_at: ago(3 * 3600),
        finished_at: null,
        duration_s: null,
        passed: null,
        failed: null,
        errors: null,
        skipped: null,
        exit: null,
        cut_short: true,
      },
      cut_short_7d: 1,
    });
    const data = {
      ...body,
      projects: [
        { ...first, suites: { pytest: killed, vitest: null, playwright: null } },
        { ...first, id: "h:9", name: "Unreadable One", error: "unreadable", recorded: false, present: true },
      ],
    };
    renderWidget(def, { state: "ok", data });
    const row = suiteRow(0, "pytest");
    expect(within(row).getByRole("img", { name: "cut short" })).toBeInTheDocument();
    expect(within(row).getByText("no result")).toBeInTheDocument();
    expect(within(row).getByText("3 h ago")).toBeInTheDocument();
    expect(within(project(1)).getByText("The test record could not be read.")).toBeInTheDocument();
    // wi-f: an unreadable record is broken, not unset, and a project with runs is set up: no hint, no button
    expect(screen.queryByText("Not set up")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: COPY_LABEL })).not.toBeInTheDocument();
  });

  it("no projects: says why, in words", () => {
    renderWidget(def, {
      state: "ok",
      data: { ...body, projects: [], available: false, reason: "no launch repos" },
    });
    expect(screen.getByText("No projects to report on")).toBeInTheDocument();
    expect(screen.getByText(/Add a launch repo on the Agents page/)).toBeInTheDocument();
    expect(noProjectsText("unverified")).toMatch(/Windows Hello/);
    expect(noProjectsText("unapproved")).toMatch(/Windows Hello/);
    expect(noProjectsText("agents off")).toMatch(/agents connection/);
    expect(noProjectsText("unreadable")).toBe("The test records could not be read."); // the test-health read itself (review R8)
    expect(noProjectsText("something new")).toBe("The projects list could not be read.");
    expect(noProjectsText(null)).toBe("The projects list could not be read.");
  });

  it("the running dot pulses only with animations on (and CSS stills it under reduced motion)", () => {
    const before = useSettings.getState().animateNumbers;
    try {
      useSettings.setState({ animateNumbers: false });
      renderWidget(def, { state: "ok", data: body });
      expect(within(suiteRow(1, "Vitest")).getByRole("img", { name: "running" })).toHaveAttribute(
        "data-animate",
        "off",
      );
    } finally {
      useSettings.setState({ animateNumbers: before });
    }
  });

  it("the status rules", () => {
    expect(suiteStatus(suite())).toEqual({ tone: "green", label: "passed" });
    expect(suiteStatus(suite({ last: run({ exit: 1 }) })).label).toBe("failed");
    expect(suiteStatus(suite({ last: run({ errors: 2 }) })).label).toBe("failed");
    expect(suiteStatus(suite({ last: run({ failed: 1, cut_short: true }) })).label).toBe("cut short");
    expect(suiteStatus(suite({ last: null, running: { started_at: ago(5) } })).label).toBe("running");
    expect(suiteStatus(suite({ last: null })).label).toBe("no result");
  });
});

describe("tests: the flaky popover", () => {
  it("opens and closes by keyboard, and lists the ids at every privacy level", async () => {
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: body }, "full");
    const chip = screen.getByRole("button", { name: "flaky: 1" });
    expect(chip).toHaveAttribute("aria-expanded", "false");
    chip.focus();
    await user.keyboard("{Enter}");
    expect(chip).toHaveAttribute("aria-expanded", "true");
    const list = screen.getByRole("region", { name: "Flaky pytest tests" });
    expect(within(list).getByText(FLAKY)).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("region", { name: "Flaky pytest tests" })).not.toBeInTheDocument();
    expect(chip).toHaveFocus();
    await user.keyboard(" ");
    expect(screen.getByRole("region", { name: "Flaky pytest tests" })).toBeInTheDocument();
    await user.click(screen.getByText("No test runs recorded yet")); // a click elsewhere closes it
    expect(screen.queryByRole("region", { name: "Flaky pytest tests" })).not.toBeInTheDocument();
  });
});

describe("tests: the clock", () => {
  it("'12 min ago' ticks with the injected clock", () => {
    const stream = createStream({ url: "http://127.0.0.1:8000/api/stream", EventSource: FakeEventSource });
    const view = (now: number) => (
      <DataProvider stream={stream} queryClient={createQueryClient()}>
        <RadixTooltip.Provider>
          <PanelView
            definition={def}
            source={makeSource({ state: "ok", data: body })}
            privacy="off"
            size={def.defaultSize}
            now={now}
          />
        </RadixTooltip.Provider>
      </DataProvider>
    );
    const { rerender } = render(view(TEST_NOW));
    expect(within(suiteRow(0, "pytest")).getByText("12 min ago")).toBeInTheDocument();
    act(() => {
      rerender(view(TEST_NOW + 60_000));
    });
    expect(within(suiteRow(0, "pytest")).getByText("13 min ago")).toBeInTheDocument();
    stream.close();
  });
});

describe("tests: the source", () => {
  it("is polled every 15 s from /api/test-health, its time is generated_at, and a project entry is strict", () => {
    const polled = POLLED["test-health"];
    expect([polled.path, polled.intervalMs]).toEqual(["/api/test-health", 15_000]);
    expect(polled.time(body)).toBe(body.generated_at);
    expect(polled.error()).toBeNull();
    const first = body.projects[0];
    expect(testHealthSchema.safeParse({ ...body, projects: [{ ...first, path: "C:\\x" }] }).success).toBe(
      false,
    );
  });
});

describe("tests: formatters", () => {
  it("formatDuration", () => {
    expect(formatDuration(0.44)).toBe("0.4s");
    expect(formatDuration(9.96)).toBe("9.9s");
    expect(formatDuration(42.7)).toBe("42s");
    expect(formatDuration(60)).toBe("1m");
    expect(formatDuration(312.4)).toBe("5m 12s");
    expect(formatDuration(7200)).toBe("2h");
    expect(formatDuration(3840)).toBe("1h 4m");
    for (const bad of [-1, Number.NaN, Infinity]) expect(formatDuration(bad)).toBe("—");
  });

  it("countsText", () => {
    expect(countsText({ passed: 412, failed: 0, errors: 0 })).toBe("412 passed");
    expect(countsText({ passed: 412, failed: 3, errors: 0 })).toBe("412 passed · 3 failed");
    expect(countsText({ passed: 0, failed: 0, errors: 2 })).toBe("0 passed · 2 errors");
  });
});

describe("tests: a project that is not set up (wi-f)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("several projects, one unset: exactly one button, in that project's row", () => {
    renderWidget(def, { state: "ok", data: body });
    expect(screen.getAllByRole("button", { name: COPY_LABEL })).toHaveLength(1);
    expect(within(project(0)).queryByRole("button", { name: COPY_LABEL })).not.toBeInTheDocument();
    expect(within(project(1)).queryByRole("button", { name: COPY_LABEL })).not.toBeInTheDocument();
    expect(within(project(2)).getByRole("button", { name: COPY_LABEL })).toBeInTheDocument();
  });

  it("an unreadable record with no suites is still not unset", () => {
    const third = body.projects[2];
    if (third === undefined) throw new Error("fixture");
    renderWidget(def, {
      state: "ok",
      data: { ...body, projects: [{ ...third, error: "unreadable", present: true }] },
    });
    expect(screen.getByText("The test record could not be read.")).toBeInTheDocument();
    expect(screen.queryByText("Not set up")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: COPY_LABEL })).not.toBeInTheDocument();
  });

  it("a record whose every line was refused is a broken recorder, not unset: no hint and no button (review R1)", () => {
    const third = body.projects[2];
    if (third === undefined) throw new Error("fixture");
    renderWidget(def, {
      state: "ok",
      // (R-F4) every suite null means recorded is false: the backend's recorded is "any suite is non-null"
      data: { ...body, projects: [{ ...third, recorded: false, present: true, bad_lines: 4 }] },
    });
    expect(screen.getByText("The test record has lines that couldn't be read.")).toBeInTheDocument();
    expect(screen.queryByText("Not set up")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: COPY_LABEL })).not.toBeInTheDocument();
  });

  it.each(["off", "semi", "full"] as const)(
    "at privacy %s the button and the copied text are the same, and the names are masked as before",
    async (privacy) => {
      const user = userEvent.setup();
      const write = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
      renderWidget(def, { state: "ok", data: body }, privacy);
      await user.click(within(project(2)).getByRole("button", { name: COPY_LABEL }));
      expect(write).toHaveBeenCalledWith(setupPrompt("record"));
      expect(within(project(2)).getByRole("status")).toHaveTextContent(COPIED);
      if (privacy === "off") for (const name of NAMES) expect(screen.getByText(name)).toBeInTheDocument();
      else {
        expect(privateLeaks(NAMES)).toEqual([]);
        expect(screen.getAllByRole("img", { name: "hidden" })).toHaveLength(3);
      }
      expect(document.body.textContent).not.toContain("Mission Control dashboard"); // never on screen
    },
  );

  it("a refused write says Couldn't copy in that row", async () => {
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(new Error("denied"));
    renderWidget(def, { state: "ok", data: body });
    await user.click(within(project(2)).getByRole("button", { name: COPY_LABEL }));
    expect(within(project(2)).getByRole("status")).toHaveTextContent(NOT_COPIED);
  });
});

// wi-j1: a missing project folder and an empty record (the recorder set up, nothing run yet) are told apart from a repo
// with no record file; only that one keeps "Not set up" and the button, whose prompt asks for the test-run record alone.
describe("tests: broken and set up are told apart from not set up (wi-j1)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });
  const empty = (over: Partial<TestHealth["projects"][number]>) => {
    const third = body.projects[2];
    if (third === undefined) throw new Error("fixture");
    return { ...third, ...over };
  };

  it.each([
    [
      "the project folder is missing",
      { error: "no project", present: false } as const,
      "Project folder not found.",
    ],
    ["the record is there but empty", { present: true } as const, "Recorder set up, no runs yet."],
  ])("%s: its own sentence, no Not set up and no button", (_case, over, text) => {
    renderWidget(def, { state: "ok", data: { ...body, projects: [empty(over)] } });
    const row = project(0);
    expect(
      within(row)
        .getAllByRole("paragraph")
        .map((p) => p.textContent),
    ).toEqual([text]);
    expect(within(row).queryByText("Not set up")).not.toBeInTheDocument();
    expect(within(row).queryByText(".mc/test-runs.jsonl")).not.toBeInTheDocument();
    expect(within(row).queryByRole("button", { name: COPY_LABEL })).not.toBeInTheDocument();
  });

  it("a missing folder wins over every other signal (it is never unset or 'no runs yet')", () => {
    renderWidget(def, {
      state: "ok",
      data: { ...body, projects: [empty({ error: "no project", present: true, bad_lines: 3 })] },
    });
    expect(screen.getByText("Project folder not found.")).toBeInTheDocument();
    expect(screen.queryByText(/couldn't be read|Recorder set up/)).not.toBeInTheDocument();
  });

  it("a present record with runs shows its suites, not the recorder line", () => {
    renderWidget(def, { state: "ok", data: { ...body, projects: body.projects.slice(0, 1) } });
    expect(screen.queryByText("Recorder set up, no runs yet.")).not.toBeInTheDocument();
    expect(within(project(0)).getByRole("list", { name: "Test suites" })).toBeInTheDocument();
  });

  it("of four projects only the one without a record file offers the prompt, and it asks for the record alone", async () => {
    const user = userEvent.setup();
    const write = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    const data = {
      ...body,
      projects: [
        empty({ id: "h:5", error: "no project" }),
        empty({ id: "h:6", present: true }),
        empty({ id: "h:7" }),
        empty({ id: "h:8", error: "unreadable", present: true }),
      ],
    };
    renderWidget(def, { state: "ok", data });
    expect(
      [0, 1, 2, 3].map((i) => within(project(i)).queryAllByRole("button", { name: COPY_LABEL }).length),
    ).toEqual([0, 0, 1, 0]);
    await user.click(within(project(2)).getByRole("button", { name: COPY_LABEL }));
    expect(write).toHaveBeenCalledWith(setupPrompt("record"));
    const copied = write.mock.calls[0]?.[0] ?? "";
    expect(copied).toContain(".mc/");
    expect(copied).not.toContain("docs/progress.md");
  });

  it.each(["off", "semi", "full"] as const)(
    "at privacy %s the new sentences show as they are and the names are masked as before",
    (privacy) => {
      const names = ["Secret Missing One", "Secret Empty Two"];
      const data = {
        ...body,
        projects: [
          empty({ id: "h:5", name: names[0] ?? "", error: "no project" }),
          empty({ id: "h:6", name: names[1] ?? "", present: true }),
        ],
      };
      renderWidget(def, { state: "ok", data }, privacy);
      expect(screen.getByText("Project folder not found.")).toBeInTheDocument();
      expect(screen.getByText("Recorder set up, no runs yet.")).toBeInTheDocument();
      if (privacy === "off") for (const name of names) expect(screen.getByText(name)).toBeInTheDocument();
      else {
        expect(privateLeaks(names)).toEqual([]);
        expect(screen.getAllByRole("img", { name: "hidden" })).toHaveLength(2);
      }
    },
  );

  it("the schema takes the new error and present, and refuses an unknown error or a missing present", () => {
    const parse = (projects: unknown[]) => testHealthSchema.safeParse({ ...body, projects }).success;
    for (const error of TEST_ERRORS) expect(parse([empty({ error })])).toBe(true);
    expect(parse([{ ...empty({}), error: "C:\\secret is gone" }])).toBe(false);
    const older: Record<string, unknown> = { ...empty({}) };
    Reflect.deleteProperty(older, "present");
    expect(parse([older])).toBe(false);
  });
});
