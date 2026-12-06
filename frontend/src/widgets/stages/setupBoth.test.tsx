import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { StageProgress, StageProject, TestHealth, TestHealthProject } from "@/api/schemas";
import type { Source, SourceKey } from "@/api/useSource";
import { server } from "@/test/server";
import { TEST_API_BASE } from "@/test/setup";
import { makeSource, privateLeaks, renderWidget, type PanelState } from "../test-utils";
import testsDef from "../tests/index";
import { COPY_LABEL } from "./CopySetupPrompt";
import stagesDef from "./index";
import { alsoMissing, progressFileMissing, progressMissing, recordMissing } from "./setupMissing";
import { setupPrompt } from "./setupPrompt";

// wi-k: a repo missing both files gets one paste from either card. Each card's button reads the other card's source
// (its second `sources` key) and asks for "both" only when that source confirms the same project (by id) is missing its
// file too; otherwise only the card's own file. Most tests drive the other source directly (`other.source`, through a
// pass-through mock of useSource, so loading, unavailable and stale are exact); the last ones run the real hook on MSW.

const other = vi.hoisted(() => {
  /** `seen`: each status the real hook returned for a key, so a test can wait until the other route has really failed. */
  const state: { key: string | null; source: unknown; seen: string[] } = {
    key: null,
    source: null,
    seen: [],
  };
  return state;
});
vi.mock("@/api/useSource", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/api/useSource")>();
  return {
    ...real,
    useSource: (key: SourceKey) => {
      if (key === other.key) return other.source;
      const result = real.useSource(key);
      other.seen.push(`${key}:${result.status}`);
      return result;
    },
  };
});

const NAMES = ["Secret Both Missing", "Secret Has Both"];
const GENERATED = "2026-11-14T11:59:00Z";
const UNSET_ID = "p:unset";

const stageProject = (over: Partial<StageProject> = {}): StageProject => ({
  id: UNSET_ID,
  name: NAMES[0] ?? "",
  source: "none",
  stage: null,
  sub_stage: null,
  step: null,
  state: null,
  updated: null,
  strip: null,
  truncated: false,
  error: "no docs",
  progress_file: "missing",
  ...over,
});
const setStage = stageProject({
  id: "p:set",
  name: NAMES[1] ?? "",
  source: "progress",
  stage: "2",
  step: "wi-k",
  state: "building",
  error: null,
  progress_file: "ok",
});
const stages = (projects: StageProject[]): StageProgress => ({
  projects,
  reason: null,
  generated_at: GENERATED,
});

const run = {
  started_at: GENERATED,
  finished_at: GENERATED,
  duration_s: 3,
  passed: 4,
  failed: 0,
  errors: 0,
  skipped: 0,
  exit: 0,
  cut_short: false,
};
const healthProject = (over: Partial<TestHealthProject> = {}): TestHealthProject => ({
  id: UNSET_ID,
  name: NAMES[0] ?? "",
  suites: { pytest: null, vitest: null, playwright: null },
  recorded: false,
  present: false,
  bad_lines: 0,
  error: null,
  ...over,
});
const setHealth = healthProject({
  id: "p:set",
  name: NAMES[1] ?? "",
  suites: {
    pytest: { last: run, runs_7d: 1, cut_short_7d: 0, flaky: [], running: null },
    vitest: null,
    playwright: null,
  },
  recorded: true,
  present: true,
});
const health = (projects: TestHealthProject[]): TestHealth => ({
  projects,
  available: projects.length > 0,
  reason: null,
  generated_at: GENERATED,
});

/** Each card: its definition, its own answer (one unset project plus one set up), the other key, and its own file. */
const CARDS = [
  {
    card: "Stage progress",
    def: stagesDef,
    own: stages([stageProject(), setStage]),
    otherKey: "test-health",
    file: "progress",
    /** The other answer listing `project` (the unset id unless changed). */
    otherWith: (over: Partial<TestHealthProject>) => health([healthProject(over), setHealth]),
    otherSetUp: health([healthProject({ present: true }), setHealth]),
  },
  {
    card: "Build and test health",
    def: testsDef,
    own: health([healthProject(), setHealth]),
    otherKey: "stage-progress",
    file: "record",
    otherWith: (over: Partial<StageProject>) => stages([stageProject(over), setStage]),
    otherSetUp: stages([stageProject({ source: "briefs", error: null, progress_file: "missing" }), setStage]),
  },
] as const;

afterEach(() => {
  other.key = null;
  other.source = null;
  other.seen.length = 0;
  vi.restoreAllMocks();
});

/** A user, and the clipboard write spied on (userEvent.setup() puts in its own clipboard, so the spy comes after it). */
function clipboardUser() {
  const user = userEvent.setup();
  const write = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
  return { user, write };
}

/** The other source in a state, as `useSource` would return it. */
function setOther(key: string, state: PanelState, data?: unknown): void {
  other.key = key;
  other.source = makeSource({
    state,
    data,
    error: state === "ok" || state === "loading" ? undefined : "unreachable",
  });
}

async function copied(card: string): Promise<string> {
  const { user, write } = clipboardUser();
  const region = screen.getByRole("region", { name: card });
  await user.click(within(region).getByRole("button", { name: COPY_LABEL }));
  expect(write).toHaveBeenCalledTimes(1);
  return String(write.mock.calls[0]?.[0]);
}

describe.each(CARDS)("$card: one paste when the project is missing both files", (c) => {
  it("copies both parts when the other source confirms the same project is missing its file", async () => {
    setOther(c.otherKey, "ok", c.otherWith({}));
    renderWidget(c.def, { state: "ok", data: c.own });
    expect(await copied(c.card)).toBe(setupPrompt("both"));
  });

  it.each([
    [
      "loading",
      () => {
        setOther(c.otherKey, "loading");
      },
    ],
    [
      "unavailable (its fetch failed)",
      () => {
        setOther(c.otherKey, "unavailable");
      },
    ],
    [
      "stale (its last poll failed), even though it says the file is missing",
      () => {
        setOther(c.otherKey, "stale", c.otherWith({}));
      },
    ],
    [
      "ok, and the project has the other file",
      () => {
        setOther(c.otherKey, "ok", c.otherSetUp);
      },
    ],
    [
      "ok, and it does not list the project",
      () => {
        setOther(c.otherKey, "ok", c.otherWith({ id: "p:other" }));
      },
    ],
    [
      "ok, and only a project of the same name but another id is missing",
      () => {
        setOther(c.otherKey, "ok", c.otherWith({ id: "p:twin", name: NAMES[0] ?? "" }));
      },
    ],
  ])("copies only its own file when the other source is %s", async (_case, arrange) => {
    arrange();
    renderWidget(c.def, { state: "ok", data: c.own });
    expect(await copied(c.card)).toBe(setupPrompt(c.file));
  });

  it("the other source failing changes nothing else on the card: no error, no stale pill, the same meta and body", () => {
    const look = (state: PanelState, data?: unknown) => {
      setOther(c.otherKey, state, data);
      const view = renderWidget(c.def, { state: "ok", data: c.own });
      const region = screen.getByRole("region", { name: c.card });
      const html = region.outerHTML.replace(/_r_[0-9a-z]+_|«[^»]*»|:r[0-9a-z]+:/g, "ID"); // useId's ids differ per render
      expect(region).not.toHaveAttribute("aria-busy");
      expect(within(region).queryByRole("button", { name: /^Stale/ })).not.toBeInTheDocument();
      expect(within(region).queryByText("Not available yet")).not.toBeInTheDocument();
      expect(within(region).queryByRole("alert")).not.toBeInTheDocument();
      expect(within(region).getByText("2 projects")).toBeInTheDocument();
      view.unmount();
      return html;
    };
    const base = look("ok", c.otherWith({}));
    expect(look("unavailable")).toBe(base);
    expect(look("stale", c.otherWith({}))).toBe(base);
    expect(look("loading")).toBe(base);
  });

  it.each(["off", "semi", "full"] as const)(
    "at privacy %s the button copies both, the label is the same, and the names stay masked",
    async (privacy) => {
      setOther(c.otherKey, "ok", c.otherWith({}));
      renderWidget(c.def, { state: "ok", data: c.own }, privacy);
      expect(await copied(c.card)).toBe(setupPrompt("both"));
      if (privacy === "off") for (const name of NAMES) expect(screen.getByText(name)).toBeInTheDocument();
      else {
        expect(privateLeaks(NAMES)).toEqual([]);
        // both names masked (Stage progress also masks the set-up project's step)
        expect(screen.getAllByRole("img", { name: "hidden" }).length).toBeGreaterThanOrEqual(2);
      }
      expect(document.body.textContent).not.toContain("Mission Control dashboard"); // the prompt is never on screen
    },
  );
});

describe("the real hook: each card reads the other route by its id", () => {
  it.each(CARDS)(
    "$card copies both when the other route lists the project as missing its file",
    async (c) => {
      const path = c.otherKey === "test-health" ? "/api/test-health" : "/api/stage-progress";
      server.use(http.get(`${TEST_API_BASE}${path}`, () => HttpResponse.json(c.otherWith({}))));
      renderWidget(c.def, { state: "ok", data: c.own });
      const { user, write } = clipboardUser();
      const button = within(screen.getByRole("region", { name: c.card })).getByRole("button", {
        name: COPY_LABEL,
      });
      // the other route answers after the first render: click until the copy is the joint one (at most a few polls)
      await waitFor(async () => {
        write.mockClear();
        await user.click(button);
        expect(write).toHaveBeenCalledWith(setupPrompt("both"));
      });
    },
  );

  it.each(CARDS)("$card copies its own file when the other route fails", async (c) => {
    const path = c.otherKey === "test-health" ? "/api/test-health" : "/api/stage-progress";
    server.use(
      http.get(`${TEST_API_BASE}${path}`, () =>
        HttpResponse.json({ detail: { error: "boom" } }, { status: 500 }),
      ),
    );
    renderWidget(c.def, { state: "ok", data: c.own });
    // (review 5) wait until the button has seen the failure itself, not only the request: loading also copies own
    await waitFor(() => {
      expect(other.seen).toContain(`${c.otherKey}:unavailable`);
    });
    expect(await copied(c.card)).toBe(setupPrompt(c.file));
  });
});

describe("the rules", () => {
  const id = UNSET_ID;
  const recordSource = (state: PanelState, projects: TestHealthProject[]) =>
    makeSource({ state, data: health(projects) }) as Source<TestHealth>;

  it("alsoMissing is true only for ok, fresh data that lists the id as missing", () => {
    expect(alsoMissing(recordSource("ok", [healthProject()]), id, recordMissing)).toBe(true);
    expect(alsoMissing(recordSource("stale", [healthProject()]), id, recordMissing)).toBe(false);
    expect(alsoMissing(recordSource("loading", []), id, recordMissing)).toBe(false);
    expect(alsoMissing(recordSource("unavailable", []), id, recordMissing)).toBe(false);
    expect(alsoMissing(recordSource("ok", [healthProject({ id: "p:2" })]), id, recordMissing)).toBe(false);
    expect(alsoMissing(recordSource("ok", [healthProject({ present: true })]), id, recordMissing)).toBe(
      false,
    );
  });

  it("recordMissing is the Build and test health card's own 'Not set up', and nothing else", () => {
    const cases: [Partial<TestHealthProject>, boolean][] = [
      [{}, true],
      [{ present: true }, false], // the recorder is set up, nothing has run
      [{ error: "no project" }, false],
      [{ error: "unreadable", present: true }, false],
      [{ present: true, bad_lines: 3 }, false],
      [{ suites: setHealth.suites, recorded: true, present: true }, false],
    ];
    for (const [over, missing] of cases) {
      expect(recordMissing(healthProject(over))).toBe(missing);
      setOther("stage-progress", "loading");
      const view = renderWidget(testsDef, { state: "ok", data: health([healthProject(over)]) });
      expect(screen.queryAllByRole("button", { name: COPY_LABEL })).toHaveLength(missing ? 1 : 0);
      view.unmount();
    }
  });

  it("progressMissing is the Stage progress card's own 'Not set up', and nothing else", () => {
    const cases: [Partial<StageProject>, boolean][] = [
      [{}, true],
      [{ error: null }, true], // a docs folder with neither progress.md nor a brief
      [{ error: "no project", progress_file: null }, false],
      [{ error: "unreadable", progress_file: null }, false],
      [{ error: "no block", progress_file: "no block" }, false],
      [{ source: "briefs", error: null }, false],
      [{ source: "progress", error: null, progress_file: "ok" }, false],
    ];
    for (const [over, missing] of cases) {
      expect(progressMissing(stageProject(over))).toBe(missing);
      setOther("test-health", "loading");
      const view = renderWidget(stagesDef, { state: "ok", data: stages([stageProject(over)]) });
      expect(screen.queryAllByRole("button", { name: COPY_LABEL })).toHaveLength(missing ? 1 : 0);
      view.unmount();
    }
  });

  it("the tests card adds the progress part only when the backend also says progress.md is not there (review 7)", () => {
    expect(progressFileMissing(stageProject())).toBe(true);
    expect(progressFileMissing(stageProject({ error: null }))).toBe(true);
    expect(progressFileMissing(stageProject({ error: "no docs", progress_file: null }))).toBe(true);
    for (const progress_file of ["ok", "no block", "refused"] as const)
      expect(progressFileMissing(stageProject({ error: null, progress_file }))).toBe(false);
  });

  it("both cards list the other's source second, so the frame keeps following their own", () => {
    expect(stagesDef.sources).toEqual(["stage-progress", "test-health"]);
    expect(testsDef.sources).toEqual(["test-health", "stage-progress"]);
  });
});
