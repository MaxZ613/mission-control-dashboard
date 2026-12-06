import { describe, expect, it } from "vitest";
import {
  AGENT_REQUEST_TEXT,
  summarySections,
  REAL_PROFILE_CHIP_TEXT,
  startsCollapsed,
  summaryCallouts,
  summaryHeadline,
  type HeadlineFieldId,
} from "./summarySections";
import {
  DECISION_SUMMARY,
  JOB_REQUEST_SUMMARY,
  JOB_SUMMARY,
  LOOP_SUMMARY,
  REQUEST_SUMMARY,
  RESTART_SUMMARY,
  SANDBOX_JOB_SUMMARY,
  SCRIPT_SUMMARY,
  SETTINGS_CALLOUT_SUMMARY,
  SETTINGS_HAND_EDIT_SUMMARY,
  SETTINGS_SUMMARY,
  TASK_SUMMARY,
} from "./summaryFixtures";

const SOAK_ABOUT =
  "Watches the running dashboard and collector for the minutes you pick while you use agents, and records only counts, timings, CPU and RAM; starts no agent.";
const RESTART_ABOUT =
  "Stops the collector and lets its logon task start it again; running agents keep going and are picked up again.";
const FULL_ABOUT =
  "Runs the full pytest suite in a new worktree at the commit you pick; the worktree and its branch stay after the run.";

/* wi-i: the headline, from the rows and callouts the summary already has (summaryFixtures: the collector's own lines). */

const fields = (summary: string, may = false) =>
  Object.fromEntries((summaryHeadline(summary, may)?.fields ?? []).map((f) => [f.id, f.text])) as Partial<
    Record<HeadlineFieldId, string>
  >;
const chipIds = (summary: string, may = false) => summaryHeadline(summary, may)?.chips.map((c) => c.id) ?? [];
const without = (summary: string, prefix: string) =>
  summary
    .split("\n")
    .filter((l) => !l.startsWith(prefix))
    .join("\n");

describe("summaryHeadline: what runs, where, the model or profile", () => {
  it.each([
    [
      "a task launch",
      TASK_SUMMARY,
      {
        what: "Implementer",
        brief: "docs/briefs/b1.md",
        where: "Orion · mc/implementer-1b2c3d4e (a new worktree)",
        model: "opus · acceptEdits mode",
      },
    ],
    [
      "a saved job (the real profile)",
      JOB_SUMMARY,
      {
        about: SOAK_ABOUT,
        what: "Real-agent soak",
        where: "Mission Control",
        model: "No model (a saved job) · real profile",
      },
    ],
    [
      "a saved job in the sandbox (a new worktree)",
      SANDBOX_JOB_SUMMARY,
      {
        about: FULL_ABOUT,
        what: "Full test run",
        where:
          "Mission Control · %LOCALAPPDATA%\\MissionControl\\worktrees\\h-7a6b5c4d3e2f1a0b\\mc-1a2b3c4d (it and its branch stay after the run, like every launch's)",
        model: "No model (a saved job) · sandbox profile",
      },
    ],
    [
      "the collector restart",
      RESTART_SUMMARY,
      {
        about: RESTART_ABOUT,
        what: "Restart the collector",
        where: "Mission Control",
        model: "No model (a dashboard job)",
      },
    ],
    [
      "a launch request (the brief's own lines never feed it)",
      REQUEST_SUMMARY,
      {
        what: "Implementer",
        brief: "docs/briefs/b1.md",
        where: "Orion · mc/implementer-1b2c3d4e (a new worktree)",
        model: "opus · acceptEdits mode",
      },
    ],
    [
      "a loop launch",
      LOOP_SUMMARY,
      { what: "Schedule the week", where: "mc-loop-calendar", model: "writer sonnet, grader haiku" },
    ],
    ["a settings change (no field)", SETTINGS_SUMMARY, {}],
    [
      "a loop decision (review R1: it runs nothing, so no What runs)",
      DECISION_SUMMARY,
      { decision: "approve version 3", where: "mc-loop-calendar" },
    ],
  ])("%s", (_kind, summary, expected) => {
    expect(fields(summary)).toEqual(expected);
  });

  it("labels the model line with the profile when the summary names one", () => {
    const labels = (s: string) => summaryHeadline(s, false)?.fields.map((f) => f.label);
    expect(labels(TASK_SUMMARY)).toEqual(["What runs", "Brief", "Where", "Model"]);
    expect(labels(JOB_SUMMARY)).toEqual(["What it does", "What runs", "Where", "Model and profile"]);
    expect(labels(RESTART_SUMMARY)).toEqual(["What it does", "What runs", "Where", "Model"]);
  });

  it.each([
    ["Template: ", TASK_SUMMARY, "what"],
    ["Job: ", JOB_SUMMARY, "what"],
    ["Loop: ", LOOP_SUMMARY, "what"],
    ["Repository: ", RESTART_SUMMARY, "where"],
    ["Repository: ", LOOP_SUMMARY, "where"],
    ["Models: ", LOOP_SUMMARY, "model"],
  ])("a summary without its %s line leaves that field out", (prefix, summary, id) => {
    const before = fields(summary);
    const after = fields(without(summary, prefix));
    expect(before[id as HeadlineFieldId]).toBeDefined();
    expect(after[id as HeadlineFieldId]).toBeUndefined();
  });

  it("each part of a line is left out on its own: the branch, the worktree, the mode, the profile, the job's tail", () => {
    expect(fields(without(TASK_SUMMARY, "Branch: ")).where).toBe("Orion");
    expect(fields(without(TASK_SUMMARY, "Repository: ")).where).toBe(
      "mc/implementer-1b2c3d4e (a new worktree)",
    );
    expect(fields(without(without(TASK_SUMMARY, "Repository: "), "Branch: ")).where).toBeUndefined();
    expect(fields(without(TASK_SUMMARY, "Permission mode: ")).model).toBe("opus");
    expect(fields(without(TASK_SUMMARY, "Model: ")).model).toBeUndefined(); // the mode alone is not a model
    expect(fields(without(JOB_SUMMARY, "Environment: ")).model).toBe("No model (a saved job)");
    expect(chipIds(without(JOB_SUMMARY, "Environment: "))).not.toContain("real-profile");
    // a title line without the "; a saved job, no model" tail: no model line at all
    expect(fields("Job: Soak (soak), version 555555555555").model).toBeUndefined();
    expect(fields("Job: Soak (soak), version 555555555555").what).toBe("Soak");
  });

  it("a key on two lines can't tell which is meant: that field is left out, never guessed", () => {
    expect(fields(`${TASK_SUMMARY}\nModel: haiku`).model).toBeUndefined();
    expect(fields(`${TASK_SUMMARY}\nRepository: Vega (id h:0)`).where).toBe(
      "mc/implementer-1b2c3d4e (a new worktree)",
    );
    expect(fields(`Template: a (a), version 1\nJob: b (b), version 2`).what).toBeUndefined();
  });

  it("keeps a title it can't split, a privacy level's repo id, and an unknown environment's words out", () => {
    expect(fields("Template: smoke").what).toBe("smoke");
    expect(fields("Template: implementer (Implement a brief) version 1234567890ab").what).toBe("implementer");
    expect(fields("Template: A (b) title (c), version 0a").what).toBe("A (b) title");
    expect(fields("Repository: id h:7a6b5c4d3e2f1a0b").where).toBe("id h:7a6b5c4d3e2f1a0b");
    expect(fields("Template: s (s), version 1; a script, no model\nEnvironment: built new").model).toBe(
      "No model (a script)",
    );
    expect(fields("Template: ").what).toBeUndefined();
    expect(fields("Template: s (s), version 1; ").model).toBeUndefined();
    // review R6: a loop's goal is free text: shown whole, never cut at "; " (only titles have a tail)
    expect(fields("Loop: Speed up X; keep accuracy (calendar, run 1a2b)")).toEqual({
      what: "Speed up X; keep accuracy",
    });
    expect(fields("Job: J (j), version 1; a saved job; odd, no model").model).toBe("No model (odd)");
    expect(fields("Job: J (j), version 1; a saved job").model).toBe("a saved job");
  });

  it("is no headline at all when no field can be built and there is no callout", () => {
    expect(summaryHeadline(SETTINGS_SUMMARY, false)).toBeNull();
    expect(summaryHeadline("Template smoke (version aaaaaaaaaaaa)\nModel haiku", false)).toBeNull();
    expect(summaryHeadline("", false)).toBeNull();
  });
});

describe("summaryHeadline: a chip for every callout", () => {
  it("has one chip per callout, in the callouts' order and words, the agent's request first and in full", () => {
    for (const [summary, may] of [
      [TASK_SUMMARY, false],
      [TASK_SUMMARY, true],
      [JOB_SUMMARY, true],
      [REQUEST_SUMMARY, false],
      [SETTINGS_CALLOUT_SUMMARY, false],
    ] as const) {
      const callouts = summaryCallouts(summary, may);
      const chips = summaryHeadline(summary, may)?.chips.filter((c) => c.id !== "real-profile");
      expect(chips?.map((c) => [c.id, c.text])).toEqual(callouts.map((c) => [c.id, c.text]));
    }
    const request = summaryHeadline(REQUEST_SUMMARY, false)?.chips[0];
    expect(request).toEqual({ id: "agent-request", short: AGENT_REQUEST_TEXT, text: AGENT_REQUEST_TEXT });
  });

  it.each([
    ["changed", "Changed since last launch: yes (was 89abcdef0123)", "Template changed"],
    ["repos-changed", "Launch repos changed since last launch: yes (a repo added)", "Launch repos changed"],
    ["unapproved-repo", "Not approved before: Vega (id h:0) at C:\\vega", "Repo not approved before"],
    ["unapproved-limits", "Limits last approved: runs at once 2", "Looser limit"],
    ["commands", "This run may run commands", "May run commands"],
    ["source", "Template source: refs/heads/v2 @ 0123456789ab", "Not from HEAD"],
    ["agent-report", "Reads a report written by an agent: review-report.md", "Reads an agent's report"],
    [
      "real-profile",
      "Environment: real. Runs with your real profile: it can read the app secret",
      "Real profile",
    ],
  ])("%s: a short chip whose full words are its text", (id, line, short) => {
    const chips = summaryHeadline(line, false)?.chips ?? [];
    expect(chips.map((c) => c.id)).toEqual([id]);
    expect(chips[0]?.short).toBe(short);
    expect(chips[0]?.text.length).toBeGreaterThan(short.length);
  });

  it("a may-run-commands launch gets its chip from the prepare's flag too; the real profile only from its line", () => {
    expect(chipIds("Template: smoke", true)).toEqual(["commands"]);
    expect(chipIds(JOB_SUMMARY, true)).toEqual(["commands", "real-profile"]);
    expect(summaryHeadline(JOB_SUMMARY, false)?.chips.at(-1)?.text).toBe(REAL_PROFILE_CHIP_TEXT);
    expect(chipIds(SANDBOX_JOB_SUMMARY)).toEqual([]);
    expect(chipIds(RESTART_SUMMARY)).toEqual([]);
    expect(chipIds("Environment: realistic")).toEqual([]);
    // review R4: a second Environment line drops the profile from the model line, never the risk chip
    const twice = `${JOB_SUMMARY}\nEnvironment: sandbox, built new`;
    expect(chipIds(twice)).toContain("real-profile");
    expect(fields(twice).model).toBe("No model (a saved job)");
  });

  it("a loop's changed grader is a chip from its own line (review R3)", () => {
    const grader = summaryHeadline(LOOP_SUMMARY, false)?.chips;
    expect(grader).toEqual([
      {
        id: "grader-changed",
        short: "Grader changed",
        text: "Grader changed since the last approved pin: 4 files.",
      },
    ]);
    expect(chipIds(without(LOOP_SUMMARY, "Grader changed"))).toEqual([]);
  });

  it("starts collapsed by kind: a task launch, saved job or restart, never a request, a loop or a settings change", () => {
    const collapses = (summary: string, may = false) =>
      startsCollapsed(summary, summaryHeadline(summary, may));
    expect(collapses(TASK_SUMMARY)).toBe(true);
    expect(collapses(JOB_SUMMARY)).toBe(true);
    expect(collapses(SANDBOX_JOB_SUMMARY)).toBe(true);
    expect(collapses(RESTART_SUMMARY)).toBe(true);
    expect(collapses(REQUEST_SUMMARY)).toBe(false); // an agent's request: every line open
    expect(collapses(LOOP_SUMMARY)).toBe(false); // a real loop launch is long, and still open
    expect(LOOP_SUMMARY.split("\n").length).toBeGreaterThan(13);
    expect(collapses(DECISION_SUMMARY)).toBe(false);
    expect(collapses(SETTINGS_HAND_EDIT_SUMMARY)).toBe(false); // a hand edit with six repos: open
    expect(collapses(SETTINGS_CALLOUT_SUMMARY)).toBe(false);
    expect(collapses(SETTINGS_SUMMARY)).toBe(false);
    // the title must be at column 0: an indented "Template:" is not a launch
    expect(collapses("  Template: x (x), version 1\nChanged since last launch: yes (was 1)")).toBe(false);
    // a loop line, even with a Template line beside it, keeps it open
    expect(collapses("Template: loop-run\nGrader pin: 1111\nRepository: r")).toBe(false);
    expect(startsCollapsed(TASK_SUMMARY, null)).toBe(false);
  });

  it("C9: at privacy semi and full the Loop line holds the name only, and the plain line feeds no field", () => {
    const semi = LOOP_SUMMARY.replace(
      "Loop: Schedule the week (calendar, run 1a2b3c4d)",
      "Loop: calendar (run 1a2b3c4d)",
    );
    expect(fields(semi)).toEqual({
      what: "calendar",
      where: "mc-loop-calendar",
      model: "writer sonnet, grader haiku",
    });
    const rows = summarySections(LOOP_SUMMARY).flatMap((s) => s.rows);
    expect(rows.map((r) => r.line).sort()).toEqual(LOOP_SUMMARY.split("\n").sort()); // every line lands somewhere
    // U-14: the plain sentence reads as a sentence (no split at its colon); "Technical:" heads the technical lines
    const plain = rows.find((r) => r.line.startsWith("It runs no agent-written code"));
    expect(plain && [plain["key"], plain.value]).toEqual([null, plain?.line]);
    const at = (prefix: string) => rows.findIndex((r) => r.line.startsWith(prefix));
    expect(rows[at("Technical:")]?.["key"]).toBeNull();
    for (const p of ["Class: ", "Model calls: ", "Templates: ", "Export: ", "Writer rules: "])
      expect(at(p)).toBeGreaterThan(at("Technical:"));
  });

  it("an indented line never feeds the headline (second review R-I-3: a grader path, a preview line)", () => {
    expect(fields(LOOP_SUMMARY)).toEqual({
      what: "Schedule the week",
      where: "mc-loop-calendar",
      model: "writer sonnet, grader haiku",
    });
    expect(chipIds(LOOP_SUMMARY)).toEqual(["grader-changed"]); // no real-profile chip from "  Environment: real."
    expect(fields("Template: t (t), version 1\n  Decision: approve\n  Branch: x\n  Model: haiku")).toEqual({
      what: "t",
    });
    expect(chipIds("  Environment: real. Runs with your real profile")).toEqual([]);
    // an indented copy beside the real line is not a duplicate either
    expect(fields(`${TASK_SUMMARY}\n  Model: haiku`).model).toBe("opus · acceptEdits mode");
  });

  it("a task launch's brief comes from its Params line's brief_path; none, no line (second review R-I-5)", () => {
    expect(fields(TASK_SUMMARY).brief).toBe("docs/briefs/b1.md");
    expect(fields(without(TASK_SUMMARY, "Params: ")).brief).toBeUndefined();
    expect(fields("Template: t (t), version 1\nParams: none").brief).toBeUndefined();
    expect(fields("Template: t (t), version 1\nParams: slot=4, brief_path=docs/x.md").brief).toBe(
      "docs/x.md",
    );
    expect(fields(JOB_SUMMARY).brief).toBeUndefined(); // a job's params are "name value; ...": no brief
    expect(fields("Template: t (t), version 1\n  Params: brief_path=evil.md").brief).toBeUndefined();
  });

  it("a settings change with a callout has a headline of chips alone", () => {
    expect(summaryHeadline(SETTINGS_CALLOUT_SUMMARY, false)).toEqual({
      fields: [],
      chips: [
        {
          id: "unapproved-repo",
          short: "Repo not approved before",
          text: "A launch repo here was not in the last approved settings.",
        },
      ],
    });
  });
});

describe("wi-i2: the About line (what the job does) leads the headline", () => {
  const SCRIPT_ABOUT =
    "Installs the frontend packages offline, then runs pytest, pnpm verify and pnpm e2e in a new worktree at the commit the review passed.";

  it.each([
    ["a saved job", JOB_SUMMARY, SOAK_ABOUT],
    ["a sandbox job", SANDBOX_JOB_SUMMARY, FULL_ABOUT],
    ["the restart", RESTART_SUMMARY, RESTART_ABOUT],
    ["the stage-end script", SCRIPT_SUMMARY, SCRIPT_ABOUT],
  ])("%s: the first line, labelled What it does, above What runs", (_kind, summary, about) => {
    const first = summaryHeadline(summary, true)?.fields;
    expect(first?.[0]).toEqual({ id: "about", label: "What it does", text: about });
    expect(first?.[1]?.label).toBe("What runs");
  });

  it("without an About line there is no What it does line, and the rest is unchanged", () => {
    for (const summary of [JOB_SUMMARY, RESTART_SUMMARY, SCRIPT_SUMMARY]) {
      const bare = without(summary, "About: ");
      expect(fields(bare).about).toBeUndefined();
      const rest = fields(summary);
      delete rest.about;
      expect(fields(bare)).toEqual(rest);
    }
    expect(fields(TASK_SUMMARY).about).toBeUndefined(); // a task launch shows its brief, never an About line
    expect(fields(LOOP_SUMMARY).about).toBeUndefined();
  });

  it("an indented About line is ignored, a duplicate is dropped, an empty one is left out", () => {
    const bare = without(JOB_SUMMARY, "About: ");
    expect(fields(`${bare}\n  About: Starts no agent, honest`).about).toBeUndefined();
    expect(fields(`${bare}\n  | About: an agent's brief line`).about).toBeUndefined();
    expect(fields(`${JOB_SUMMARY}\n  About: x`).about).toBe(SOAK_ABOUT); // an indented copy is not a duplicate
    expect(fields(`${JOB_SUMMARY}\nAbout: Starts a real agent`).about).toBeUndefined(); // two: neither is shown
    expect(fields(`${JOB_SUMMARY}\nAbout: Starts a real agent`).what).toBe("Real-agent soak"); // the rest stays
    expect(fields("Job: J (j), version 1; a saved job, no model\nAbout: ").about).toBeUndefined();
    expect(fields("About: Only a sentence")).toEqual({ about: "Only a sentence" });
  });

  it("in an agent's launch request for a job, the agent warning still leads and About comes after it", () => {
    const headline = summaryHeadline(JOB_REQUEST_SUMMARY, true);
    expect(headline?.chips[0]?.id).toBe("agent-request");
    expect(headline?.fields[0]).toEqual({ id: "about", label: "What it does", text: SOAK_ABOUT });
    expect(startsCollapsed(JOB_REQUEST_SUMMARY, headline)).toBe(false); // a request is never folded
    const lines = JOB_REQUEST_SUMMARY.split("\n");
    expect(lines.findIndex((l) => l.startsWith("Requested by an agent: "))).toBe(0);
    expect(lines.findIndex((l) => l.startsWith("About: "))).toBeGreaterThan(0);
  });

  it("stays one row in What runs, right after the title line, never dropped or doubled", () => {
    for (const summary of [JOB_SUMMARY, RESTART_SUMMARY, SCRIPT_SUMMARY, JOB_REQUEST_SUMMARY]) {
      const sections = summarySections(summary);
      const rows = sections.flatMap((s) => s.rows.map((r) => [s.id, r.line] as const));
      const abouts = rows.filter(([, line]) => line.startsWith("About: "));
      expect(abouts).toHaveLength(1);
      const runs = sections.find((s) => s.id === "runs")?.rows.map((r) => r.key);
      expect(runs?.slice(0, 2)).toEqual([summary === SCRIPT_SUMMARY ? "Template" : "Job", "About"]);
      // every summary line is in exactly one row
      expect(
        rows.length + sections.reduce((n, s) => n + s.allowed.length + s.denied.length + s.safety.length, 0),
      ).toBe(summary.split("\n").filter((l) => l !== "").length);
    }
  });

  it("an edited job's About sits beside the Template changed chip (review R-3: the sentence is the job's own claim)", () => {
    const edited = JOB_SUMMARY.replace(
      "Changed since last launch: first launch",
      "Changed since last launch: yes (was 89abcdef0123)",
    );
    const headline = summaryHeadline(edited, true);
    expect(headline?.fields[0]?.id).toBe("about");
    expect(headline?.chips.map((c) => c.id)).toContain("changed");
  });

  it("the About line keeps a job's or the restart's summary folding; it shows while folded (in the headline)", () => {
    for (const summary of [JOB_SUMMARY, RESTART_SUMMARY, SANDBOX_JOB_SUMMARY])
      expect(startsCollapsed(summary, summaryHeadline(summary, true))).toBe(true);
  });
});
