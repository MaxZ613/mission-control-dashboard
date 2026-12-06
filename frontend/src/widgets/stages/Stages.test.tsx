import { cleanup, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  PROGRESS_FILES,
  STAGE_ERRORS,
  stageProgressSchema,
  type StageProgress,
  type StageProject,
} from "@/api/schemas";
import { server } from "@/test/server";
import { TEST_API_BASE } from "@/test/setup";
import { PANEL_MATRIX, privateLeaks, renderWidget } from "../test-utils";
import def from "./index";
import { COPIED, COPY_LABEL } from "./CopySetupPrompt";
import { setupPrompt } from "./setupPrompt";
import { BROKEN, fileNote, stageLabel, stateTone, stripLabel, type StagePart } from "./Stages";
import cardStyles from "@/ui/Card.module.css";
import panelStyles from "../Panel.module.css";
import styles from "./Stages.module.css";

// wi-k: an unset project's button reads the test-run records (the card's second source). By default they list no
// project, so every button here asks for docs/progress.md alone, as before; e2e and setupBoth.test.tsx cover "both".
beforeEach(() => {
  server.use(
    http.get(`${TEST_API_BASE}/api/test-health`, () =>
      HttpResponse.json({
        projects: [],
        available: false,
        reason: null,
        generated_at: "2026-11-14T12:00:00Z",
      }),
    ),
  );
});

const NAMES = ["Secret Client Project", "Second Secret Repo", "Third Secret Repo"];
const STEPS = ["Secret Step Kilo", "wi-b-secret-redesign"];

const project = (over: Partial<StageProject>): StageProject => ({
  id: "h:1",
  name: NAMES[0] ?? "",
  source: "progress",
  stage: "5",
  sub_stage: "5.1",
  step: STEPS[0] ?? "",
  state: "building",
  updated: "2026-11-22",
  strip: { brief: true, report: true, review: false },
  truncated: false,
  error: null,
  progress_file: "ok",
  ...over,
});

const body: StageProgress = {
  projects: [
    project({}),
    project({
      id: "h:2",
      name: NAMES[1] ?? "",
      source: "briefs",
      stage: null,
      sub_stage: null,
      step: STEPS[1] ?? "",
      state: "built",
      updated: "2026-11-20",
      strip: { brief: true, report: true, review: false },
    }),
    project({
      id: "h:3",
      name: NAMES[2] ?? "",
      source: "none",
      stage: null,
      sub_stage: null,
      step: null,
      state: null,
      updated: null,
      strip: null,
      error: "no docs",
      progress_file: "missing",
    }),
  ],
  reason: null,
  generated_at: "2026-11-22T12:00:00Z",
};

/** (wi-g) The stage line is split into parts (numbers mono, words in the UI font), so it is found by its whole text: the
 * innermost element whose text is exactly `text`. */
const whole =
  (text: string) =>
  (_content: string, element: Element | null): boolean =>
    element !== null &&
    element.textContent === text &&
    [...element.children].every((child) => child.textContent !== text);

const entries = () => within(screen.getByRole("list", { name: "Projects" })).getAllByRole("listitem");

describe("stages: Panel states × privacy levels", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    renderWidget(
      def,
      { state, data: body, error: state === "unavailable" ? "unreachable" : undefined },
      privacy,
    );
    const panel = screen.getByRole("region", { name: "Stage progress" });
    if (state === "loading") {
      expect(panel).toHaveAttribute("aria-busy", "true");
      return;
    }
    if (state === "unavailable") {
      expect(screen.getByText("Not available yet")).toBeInTheDocument();
      return;
    }
    expect(entries()).toHaveLength(3);
    expect(screen.getByText("3 projects")).toBeInTheDocument();
    if (state === "stale") expect(screen.getByRole("button", { name: /^Stale/ })).toBeInTheDocument();
    // the stage numbers, the state and the strip stay visible at every level
    expect(screen.getByText(whole("Stage 5 · 5.1"))).toBeInTheDocument();
    expect(screen.getByText("building")).toBeInTheDocument();
    expect(screen.getByText("built")).toBeInTheDocument();
    expect(
      screen.getAllByRole("img", { name: "brief written, report written, review not yet" }),
    ).toHaveLength(2);
    expect(screen.getByText("No progress file or briefs found.")).toBeInTheDocument();
    if (privacy === "off") {
      for (const text of [...NAMES, ...STEPS]) expect(screen.getByText(text)).toBeInTheDocument();
      expect(screen.queryAllByRole("img", { name: "hidden" })).toHaveLength(0);
    } else {
      expect(privateLeaks([...NAMES, ...STEPS])).toEqual([]);
      expect(screen.getAllByRole("img", { name: "hidden" })).toHaveLength(5); // three names and two steps
    }
  });
});

describe("stages: each project", () => {
  it("shows the name as a heading, the stage, the updated date and, for the briefs fallback, where it came from", () => {
    renderWidget(def, { state: "ok", data: body });
    const [first, second] = entries();
    expect(
      within(first as HTMLElement).getByRole("heading", { level: 3, name: "Secret Client Project" }),
    ).toBeInTheDocument();
    expect(within(first as HTMLElement).getByText(whole("Stage 5 · 5.1"))).toBeInTheDocument();
    expect(within(first as HTMLElement).getByText(/^updated/)).toHaveTextContent("updated 2026-11-22");
    expect(within(first as HTMLElement).queryByText("from the briefs")).not.toBeInTheDocument();
    expect(within(second as HTMLElement).getByText(whole("Stage —"))).toBeInTheDocument();
    expect(within(second as HTMLElement).getByText("from the briefs")).toBeInTheDocument();
  });

  it("leaves out what the project does not give: no strip, step, state or date", () => {
    renderWidget(def, {
      state: "ok",
      data: { ...body, projects: [project({ strip: null, step: null, state: null, updated: null })] },
    });
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.queryByText(/^updated/)).not.toBeInTheDocument();
    expect(screen.queryByText(STEPS[0] ?? "")).not.toBeInTheDocument();
    expect(screen.getByText(whole("Stage 5 · 5.1"))).toBeInTheDocument();
    expect(screen.getByText("1 project")).toBeInTheDocument();
  });

  it("masks free text in the stage, state and date from semi up; numbers, known states and dates stay (review R3)", () => {
    const words = ["Acme merger launch", "Phase Bravo", "waiting on Bob at Acme", "after the Acme call"];
    const data = {
      ...body,
      projects: [
        project({
          stage: words[0] ?? "",
          sub_stage: words[1] ?? "",
          state: words[2] ?? "",
          updated: words[3] ?? "",
        }),
        project({ id: "h:2", stage: "5", sub_stage: "5.1", state: "reviewing", updated: "2026-11-21" }),
      ],
    };
    renderWidget(def, { state: "ok", data }, "off");
    for (const word of words) expect(screen.getByText(word, { exact: false })).toBeInTheDocument();
    for (const level of ["semi", "full"] as const) {
      cleanup();
      renderWidget(def, { state: "ok", data }, level);
      expect(privateLeaks(words)).toEqual([]);
      expect(screen.getByText(whole("Stage 5 · 5.1"))).toBeInTheDocument();
      expect(screen.getByText("reviewing")).toBeInTheDocument();
      expect(screen.getAllByText(/^updated/)[1]).toHaveTextContent("updated 2026-11-21");
    }
  });

  it("says when the briefs listing was cut at its cap, and only then", () => {
    renderWidget(def, { state: "ok", data: { ...body, projects: [project({ truncated: true })] } });
    expect(screen.getByText("some briefs not read (over 2000 files)")).toBeInTheDocument();
    cleanup();
    renderWidget(def, { state: "ok", data: { ...body, projects: [project({})] } });
    expect(screen.queryByText(/some briefs not read/)).not.toBeInTheDocument();
  });

  it("says when a project's docs could not be read", () => {
    renderWidget(def, {
      state: "ok",
      data: { ...body, projects: [project({ source: "none", error: "unreadable", strip: null })] },
    });
    expect(screen.getByText("This project's docs could not be read.")).toBeInTheDocument();
    expect(screen.queryByText(whole("Stage 5 · 5.1"))).not.toBeInTheDocument();
  });

  it.each([
    ["no launch repos", "No launch repos yet: add one on the Agents page."],
    ["agents off", "The agents are off here, so there is no projects list."],
    ["unapproved", "The launch repos are waiting for your approval."],
    ["unverified", "The collector could not confirm the launch repos."],
    ["unreadable", "The launch repos could not be read."],
    ["something new", "No projects to show."],
    [null, "No projects to show."],
  ])("with no projects (reason %s) it says why", (reason, sentence) => {
    renderWidget(def, { state: "ok", data: { ...body, projects: [], reason } }, "full");
    expect(screen.getByText(sentence)).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Projects" })).not.toBeInTheDocument();
  });
});

describe("stages: helpers", () => {
  it("names the strip for screen readers", () => {
    expect(stripLabel({ brief: true, report: false, review: false })).toBe(
      "brief written, report not yet, review not yet",
    );
    expect(stripLabel({ brief: true, report: true, review: true })).toBe(
      "brief written, report written, review written",
    );
  });

  it("colours the state chip by state, muted for planned and anything else", () => {
    const table: Record<string, string> = {
      building: "accent",
      reviewing: "amber",
      built: "amber",
      done: "green",
      reviewed: "green",
      blocked: "red",
      planned: "muted",
      "on hold": "muted",
      constructor: "muted", // not an inherited property
    };
    for (const [state, tone] of Object.entries(table)) expect(stateTone(state), state).toBe(tone);
  });

  it.each([
    ["5", null, "Stage 5"],
    [null, "5.1", "Sub-stage 5.1"],
  ])("writes the stage line from what is given (%s, %s)", (stage, subStage, line) => {
    renderWidget(def, {
      state: "ok",
      data: { ...body, projects: [project({ stage, sub_stage: subStage })] },
    });
    expect(screen.getByText(whole(line))).toBeInTheDocument();
  });

  it("refuses a body whose project carries a path, an unknown error or a bad strip", () => {
    expect(stageProgressSchema.safeParse(body).success).toBe(true);
    const bad = [
      { ...body, projects: [{ ...project({}), path: "C:\\secret" }] },
      { ...body, projects: [{ ...project({}), error: "C:\\secret is gone" }] },
      { ...body, projects: [{ ...project({}), strip: { brief: true, report: false } }] },
      { ...body, projects: [{ ...project({}), source: "git" }] },
    ];
    for (const value of bad) expect(stageProgressSchema.safeParse(value).success).toBe(false);
  });
});

describe("stages: a project that is not set up (wi-f)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });
  const unset = (over: Partial<StageProject> = {}) =>
    project({
      id: "h:9",
      name: "Unset Secret Repo",
      source: "none",
      stage: null,
      sub_stage: null,
      step: null,
      state: null,
      updated: null,
      strip: null,
      progress_file: "missing",
      ...over,
    });

  it.each([
    ["no docs/progress.md and no briefs", null],
    ["no docs folder at all", "no docs"],
  ] as const)("%s: says Not set up, keeps today's words below it, and offers the button", (_case, error) => {
    renderWidget(def, { state: "ok", data: { ...body, projects: [unset({ error })] } });
    const [entry] = entries();
    const row = within(entry as HTMLElement);
    expect(row.getByText("Not set up")).toBeInTheDocument();
    expect(row.getByText("No progress file or briefs found.")).toBeInTheDocument();
    expect(row.getByRole("button", { name: COPY_LABEL })).toBeInTheDocument();
    expect(row.queryByText(/^Stage/)).not.toBeInTheDocument();
    // (R-F5) the same order as Build and test health: name, Not set up, the muted line, the button
    const order = [
      row.getByRole("heading", { level: 3 }),
      row.getByText("Not set up"),
      row.getByText("No progress file or briefs found."),
      row.getByRole("button", { name: COPY_LABEL }),
    ];
    for (let i = 1; i < order.length; i += 1)
      expect(
        (order[i - 1] as HTMLElement).compareDocumentPosition(order[i] as HTMLElement) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
  });

  it("a repo whose docs could not be read is broken, not unset: no hint and no button", () => {
    renderWidget(def, { state: "ok", data: { ...body, projects: [unset({ error: "unreadable" })] } });
    expect(screen.getByText("This project's docs could not be read.")).toBeInTheDocument();
    expect(screen.queryByText("Not set up")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: COPY_LABEL })).not.toBeInTheDocument();
  });

  it("a project with progress or briefs has no button", () => {
    renderWidget(def, { state: "ok", data: { ...body, projects: body.projects.slice(0, 2) } });
    expect(screen.queryByText("Not set up")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: COPY_LABEL })).not.toBeInTheDocument();
  });

  it("several projects, one unset: exactly one button, in that project's row", () => {
    const data = {
      ...body,
      projects: [...body.projects.slice(0, 2), unset(), unset({ id: "h:10", error: "unreadable" })],
    };
    renderWidget(def, { state: "ok", data });
    expect(screen.getAllByRole("button", { name: COPY_LABEL })).toHaveLength(1);
    const rows = entries();
    expect(rows.map((row) => within(row).queryAllByRole("button", { name: COPY_LABEL }).length)).toEqual([
      0, 0, 1, 0,
    ]);
    expect(within(rows[2] as HTMLElement).getByText("Not set up")).toBeInTheDocument();
  });

  it.each(["off", "semi", "full"] as const)(
    "at privacy %s the button and the copied text are the same, and the name is masked as before",
    async (privacy) => {
      const user = userEvent.setup();
      const write = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
      renderWidget(def, { state: "ok", data: { ...body, projects: [unset()] } }, privacy);
      const button = screen.getByRole("button", { name: COPY_LABEL });
      await user.click(button);
      expect(write).toHaveBeenCalledWith(setupPrompt("progress"));
      expect(screen.getByRole("status")).toHaveTextContent(COPIED);
      expect(screen.getByText("Not set up")).toBeInTheDocument();
      if (privacy === "off") expect(screen.getByText("Unset Secret Repo")).toBeInTheDocument();
      else {
        expect(privateLeaks(["Unset Secret Repo"])).toEqual([]);
        expect(screen.getAllByRole("img", { name: "hidden" })).toHaveLength(1);
      }
      expect(document.body.textContent).not.toContain("Mission Control dashboard"); // never on screen
    },
  );
});

// wi-g (docs/briefs/wi-g-stage-type.md): the stage line at a calm size, the "Stage " prefix only before a number, words in
// the UI font and numbers mono, both lines clamped to two with the full text in a tooltip that follows the masking.
const LONG = {
  stage: "Step 7 — README and write-up",
  subStage: "held-out results in",
  stage2: "Training labels and evaluation",
  subStage2: "Features judged by the D108 yardstick",
  step: "Write the held-out evaluation section of the README with the final numbers and the caveats in plain words",
};

describe("stages: the stage line's words (wi-g)", () => {
  const text = (parts: readonly StagePart[]) => parts.map((part) => part.text).join("");
  // n: a number (mono); w: the planner's words (masked); f: fixed or kind text. `s` marks a sub-stage part.
  const n = (t: string, sub = false): StagePart => ({ text: t, plain: true, mono: true, sub });
  const w = (t: string, sub = false): StagePart => ({ text: t, plain: false, mono: false, sub });
  const f = (t: string, sub = false): StagePart => ({ text: t, plain: true, mono: false, sub });
  const s = true;

  it.each<[string, string | null, string | null, StagePart[]]>([
    ["a number", "5", null, [f("Stage "), n("5")]],
    ["a number and a sub-stage number", "5", "5.1", [f("Stage "), n("5"), f(" · "), n("5.1", s)]],
    [
      "a number and a sub-stage in words",
      "5",
      "held-out results in",
      [f("Stage "), n("5"), f(" · "), w("held-out results in", s)],
    ],
    ["a number with one trailing letter (R-G4)", "2a", null, [f("Stage "), n("2a")]],
    ["two trailing letters are words", "2ab", null, [w("2ab")]],
    ["words", "Training labels and evaluation", null, [w("Training labels and evaluation")]],
    [
      "words that start with Step",
      "Step 7 — README and write-up",
      "held-out results in",
      [w("Step 7 — README and write-up"), f(" · "), w("held-out results in", s)],
    ],
    ["lowercase stage 2: a kind and a number, plain (R-G4)", "stage 2", null, [f("stage "), n("2")]],
    ["Phase 3 with a sub-stage number", "Phase 3", "3.2", [f("Phase "), n("3"), f(" · "), n("3.2", s)]],
    [
      "Milestone and Sprint",
      "Milestone 2",
      "Sprint 14",
      [f("Milestone "), n("2"), f(" · "), f("Sprint ", s), n("14", s)],
    ],
    ["a kind word with no space, and a letter", "Step7b", null, [f("Step"), n("7b")]],
    ["a kind word and a dotted number", "STAGE 5.1", null, [f("STAGE "), n("5.1")]],
    ["a kind word with more words stays masked", "Phase 3 rollout", null, [w("Phase 3 rollout")]],
    ["a kind word alone stays masked", "Sprint", null, [w("Sprint")]],
    ["an unknown kind word stays masked", "Wave 2", null, [w("Wave 2")]],
    ["a sub-stage number only", null, "5.1", [f("Sub-stage ", s), n("5.1", s)]],
    ["a sub-stage kind and number only", null, "Step 2", [f("Step ", s), n("2", s)]],
    ["a sub-stage in words only", null, "Sub-stage held-out", [w("Sub-stage held-out", s)]],
    ["neither", null, null, [f("Stage —")]],
    ["whitespace around a number", "  5 ", " 5.1  ", [f("Stage "), n("5"), f(" · "), n("5.1", s)]],
    ["whitespace only, as if not given", "   ", "", [f("Stage —")]],
    ["a blank stage with a sub-stage", " ", "2.3", [f("Sub-stage ", s), n("2.3", s)]],
    ["invisible characters only, as if not given (R-G5)", "​‍", "­ ⁠", [f("Stage —")]],
    ["invisible characters around a number (R-G5)", "​5​", null, [f("Stage "), n("5")]],
  ])("%s", (_case, stage, subStage, parts) => {
    expect(stageLabel(stage, subStage)).toEqual(parts);
  });

  it("never writes Stage in front of a value that already names its kind", () => {
    for (const lead of ["Stage", "Step", "Phase", "Milestone", "Sprint", "STAGE", "step"]) {
      expect(text(stageLabel(`${lead} 7`, null))).toBe(`${lead} 7`);
      expect(text(stageLabel(`${lead} 7 — README`, null))).toBe(`${lead} 7 — README`);
    }
    expect(text(stageLabel(null, "Step 2"))).toBe("Step 2");
  });

  it.each(["semi", "full"] as const)(
    "at %s a kind word and a number stay readable; with more words they are masked (R-G4)",
    (privacy) => {
      const data = {
        ...body,
        projects: [
          project({ stage: "Phase 3", sub_stage: "Sprint 4" }),
          project({ id: "h:2", stage: "stage 2", sub_stage: "2a" }),
          project({ id: "h:3", stage: "Step 7 — README", sub_stage: "Phase 3 rollout" }),
        ],
      };
      renderWidget(def, { state: "ok", data }, privacy);
      const [first, second, third] = entries() as [HTMLElement, HTMLElement, HTMLElement];
      expect(within(first).getByText(whole("Phase 3 · Sprint 4"))).toHaveAttribute(
        "title",
        "Phase 3 · Sprint 4",
      );
      expect(within(first).getByText("3")).toHaveClass("mono");
      expect(within(first).getByText("Phase")).not.toHaveClass("mono");
      expect(within(second).getByText(whole("stage 2 · 2a"))).toBeInTheDocument();
      expect(privateLeaks(["Step 7 — README", "README", "rollout"])).toEqual([]);
      expect(within(third).queryByText(/Step|Phase/)).not.toBeInTheDocument();
    },
  );
  it("numbers are mono and words are in the UI font, each part on its own", () => {
    renderWidget(def, {
      state: "ok",
      data: { ...body, projects: [project({ stage: "5", sub_stage: LONG.subStage })] },
    });
    const line = screen.getByText(whole(`Stage 5 · ${LONG.subStage}`));
    // the brief asks for this exact check: number parts carry the global .mono class, word parts do not
    expect(within(line).getByText("5")).toHaveClass("mono");
    expect(within(line).getByText(LONG.subStage)).not.toHaveClass("mono");
    expect(within(line).getByText("Stage")).not.toHaveClass("mono");
    expect(line).not.toHaveClass("mono");
  });

  it("at privacy off both lines are clamped and carry their full text in the tooltip and their text", () => {
    renderWidget(def, {
      state: "ok",
      data: {
        ...body,
        projects: [project({ stage: LONG.stage, sub_stage: LONG.subStage, step: LONG.step })],
      },
    });
    const full = `${LONG.stage} · ${LONG.subStage}`;
    const line = screen.getByText(whole(full)); // the whole text is in the DOM, so it is the accessible text too
    expect(line).toHaveClass(styles["stage"] ?? "missing");
    expect(line).toHaveAttribute("title", full);
    const step = screen.getByText(LONG.step);
    expect(step.closest("[title]")).toHaveAttribute("title", LONG.step);
    expect(step.closest("[title]")).toHaveClass(styles["step"] ?? "missing");
    expect(screen.queryByText(/^Stage Step/)).not.toBeInTheDocument();
  });

  it.each(["semi", "full"] as const)(
    "at %s no real text is in any attribute, and the numbers stay",
    (privacy) => {
      const words = [LONG.stage, LONG.subStage, LONG.stage2, LONG.subStage2, LONG.step];
      const data = {
        ...body,
        projects: [
          project({ stage: LONG.stage, sub_stage: LONG.subStage, step: LONG.step }),
          project({ id: "h:2", stage: LONG.stage2, sub_stage: LONG.subStage2 }),
          project({ id: "h:3", stage: "5", sub_stage: LONG.subStage }),
        ],
      };
      renderWidget(def, { state: "ok", data }, privacy);
      expect(privateLeaks([...words, ...NAMES, ...STEPS])).toEqual([]);
      // the line that keeps a number keeps a masked tooltip; one that is all words has none
      const titles = [...document.querySelectorAll("[title]")].map((el) => el.getAttribute("title") ?? "");
      expect(titles).toContain(`Stage 5 · ${"█".repeat(LONG.subStage.length)}`);
      expect(titles.every((title) => !/[a-z]{3,}/i.test(title.replace(/^Stage /, "")))).toBe(true);
      const [, , third] = entries();
      expect(within(third as HTMLElement).getByText("5")).toBeInTheDocument();
    },
  );

  it("the state chip is still there beside a long step", () => {
    renderWidget(def, {
      state: "ok",
      data: { ...body, projects: [project({ step: LONG.step.repeat(3), state: "reviewing" })] },
    });
    const chip = screen.getByText("reviewing");
    expect(chip).toBeVisible();
    // it is outside the clamped step, so the clamp can never swallow it
    expect(screen.getByText(LONG.step.repeat(3)).contains(chip)).toBe(false);
    expect(chip.closest("[title]")).toBeNull();
  });
});

// wi-j1 (docs/briefs/wi-j1-stage-signals.md): each broken case says what is wrong in plain words; only a true "not set
// up" keeps the "Not set up" look and the Copy setup prompt button, and its prompt asks for progress.md alone.
describe("stages: broken is told apart from not set up (wi-j1)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });
  const none = (over: Partial<StageProject>) =>
    project({
      id: "h:7",
      name: "Broken Secret Repo",
      source: "none",
      stage: null,
      sub_stage: null,
      step: null,
      state: null,
      updated: null,
      strip: null,
      progress_file: null,
      ...over,
    });

  const CASES = [
    ["no project", null, "Project folder not found.", null],
    ["docs refused", null, "docs is not a plain folder.", null],
    ["unreadable", null, "This project's docs could not be read.", null],
    ["no block", "no block", "progress.md has no progress block.", "Add a progress block to it."],
    ["progress refused", "refused", "progress.md is not a plain file.", null],
  ] as const;

  it.each(CASES)("%s: its own sentence, no Not set up and no button", (error, file, text, hint) => {
    renderWidget(def, { state: "ok", data: { ...body, projects: [none({ error, progress_file: file })] } });
    const row = within(entries()[0] as HTMLElement);
    const lines = row.getAllByRole("paragraph").map((p) => p.textContent);
    expect(lines).toEqual(hint === null ? [text] : [text, hint]);
    expect(row.queryByText("Not set up")).not.toBeInTheDocument();
    expect(row.queryByText("No progress file or briefs found.")).not.toBeInTheDocument();
    expect(row.queryByRole("button", { name: COPY_LABEL })).not.toBeInTheDocument();
  });

  it("every broken value of the contract has a sentence (a new value fails here first)", () => {
    const broken = STAGE_ERRORS.filter((error) => error !== "no docs");
    expect([...broken].sort()).toEqual(Object.keys(BROKEN).sort());
    expect(CASES.map(([error]) => error).sort()).toEqual([...broken].sort());
  });

  it.each([
    ["no block", "progress.md has no progress block: add one."],
    ["refused", "progress.md is not a plain file."],
  ] as const)(
    "progress.md %s with briefs: the brief shows, and the file's problem below it",
    (file, note) => {
      const briefs = project({
        source: "briefs",
        stage: null,
        sub_stage: null,
        step: STEPS[1] ?? "",
        state: "built",
      });
      renderWidget(def, { state: "ok", data: { ...body, projects: [{ ...briefs, progress_file: file }] } });
      const row = within(entries()[0] as HTMLElement);
      expect(row.getByText(STEPS[1] ?? "")).toBeInTheDocument();
      expect(row.getByText("from the briefs")).toBeInTheDocument();
      expect(row.getByText(note)).toBeInTheDocument();
      expect(row.queryByText("Not set up")).not.toBeInTheDocument();
      expect(row.queryByRole("button", { name: COPY_LABEL })).not.toBeInTheDocument();
    },
  );

  it.each(["ok", "missing", null] as const)("progress_file %s says nothing about the file", (file) => {
    const briefs = project({ source: "briefs", progress_file: file });
    renderWidget(def, { state: "ok", data: { ...body, projects: [briefs, project({ id: "h:2" })] } });
    expect(screen.queryByText(/^progress\.md/)).not.toBeInTheDocument();
  });

  it("fileNote: words only for a file that is there and wrong", () => {
    expect(fileNote("no block")).toMatch(/no progress block/);
    expect(fileNote("refused")).toMatch(/not a plain file/);
    expect([fileNote("ok"), fileNote("missing"), fileNote(null)]).toEqual([null, null, null]);
  });

  it("only a true not set up offers the prompt, and it asks for progress.md alone", async () => {
    const user = userEvent.setup();
    const write = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    const data = {
      ...body,
      projects: [
        none({ error: "no project" }),
        none({ id: "h:8", error: "no docs", progress_file: "missing" }),
        none({ id: "h:9", error: "no block", progress_file: "no block" }),
      ],
    };
    renderWidget(def, { state: "ok", data });
    const rows = entries();
    expect(rows.map((row) => within(row).queryAllByRole("button", { name: COPY_LABEL }).length)).toEqual([
      0, 1, 0,
    ]);
    await user.click(within(rows[1] as HTMLElement).getByRole("button", { name: COPY_LABEL }));
    expect(write).toHaveBeenCalledWith(setupPrompt("progress"));
    const copied = write.mock.calls[0]?.[0] ?? "";
    expect(copied).toContain("docs/progress.md");
    expect(copied).not.toContain(".mc/");
  });

  it.each(["off", "semi", "full"] as const)(
    "at privacy %s the sentences show as they are and the names are masked as before",
    (privacy) => {
      const names = CASES.map((_, i) => `${NAMES[0] ?? ""} ${String(i)}`);
      const data = {
        ...body,
        projects: CASES.map(([error, file], i) =>
          none({ id: `h:${String(i)}`, name: names[i] ?? "", error, progress_file: file }),
        ),
      };
      renderWidget(def, { state: "ok", data }, privacy);
      for (const [, , text, hint] of CASES) {
        expect(screen.getByText(text)).toBeInTheDocument();
        if (hint !== null) expect(screen.getByText(hint)).toBeInTheDocument();
      }
      if (privacy === "off") for (const name of names) expect(screen.getByText(name)).toBeInTheDocument();
      else {
        expect(privateLeaks(names)).toEqual([]);
        expect(screen.getAllByRole("img", { name: "hidden" })).toHaveLength(CASES.length);
      }
    },
  );

  // jsdom has no layout: the wrap itself is checked in the browser (e2e/wi-j1.spec.ts at the 3-column minimum)
  it("the header keeps the whole label after the title (the frame wraps it under on a narrow card, never cuts it)", () => {
    const three = { ...body, projects: [project({}), project({ id: "h:2" }), project({ id: "h:3" })] };
    renderWidget(def, { state: "ok", data: three });
    const title = screen.getByRole("heading", { level: 2, name: "Stage progress" });
    const label = screen.getByText("3 projects");
    // the label is its own box after the title in the header row: no shortened copy, nothing for a tooltip to restore
    expect(title.parentElement?.contains(label)).toBe(true);
    expect(title.compareDocumentPosition(label) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(label.textContent).toBe("3 projects");
    expect(label).not.toHaveAttribute("title");
    // (R-J1-1/2, wi-k) the wrap is Card's own `.header` rule (flex-wrap), so the label must sit in Card's header row, as
    // the title's next sibling's content: if the markup changes, this fails here instead of the wrap silently stopping
    const metaText = panelStyles["meta-text"] ?? "";
    const panel = panelStyles["panel"] ?? "";
    const cardHeader = cardStyles["header"] ?? "";
    expect([metaText, panel, cardHeader]).not.toContain("");
    expect(label).toHaveClass(metaText);
    const header = title.parentElement as HTMLElement;
    expect(header).toHaveClass(cardHeader);
    expect(title.nextElementSibling?.contains(label)).toBe(true);
    expect(header.parentElement).toHaveClass(panel);
    expect(header.parentElement).toBe(screen.getByRole("region", { name: "Stage progress" }));
  });

  it("the schema takes every new value and refuses an unknown one or a missing field", () => {
    for (const error of STAGE_ERRORS)
      expect(stageProgressSchema.safeParse({ ...body, projects: [none({ error })] }).success).toBe(true);
    for (const file of PROGRESS_FILES)
      expect(
        stageProgressSchema.safeParse({ ...body, projects: [none({ progress_file: file })] }).success,
      ).toBe(true);
    expect(
      stageProgressSchema.safeParse({ ...body, projects: [{ ...none({}), error: "C:\\secret missing" }] })
        .success,
    ).toBe(false);
    expect(
      stageProgressSchema.safeParse({ ...body, projects: [{ ...none({}), progress_file: "broken" }] })
        .success,
    ).toBe(false);
    const older: Record<string, unknown> = { ...none({}) };
    Reflect.deleteProperty(older, "progress_file");
    expect(stageProgressSchema.safeParse({ ...body, projects: [older] }).success).toBe(false);
  });
});
