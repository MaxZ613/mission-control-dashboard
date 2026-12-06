import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import {
  launchItemSchema,
  launchTemplateSchema,
  runDetailSchema,
  scoresSummary,
  type CheckCommand,
  type RunLaunch,
  type Score,
} from "@/api/agents";
import { launchItem, NO_PIPELINE, runDetailBody } from "@/test/agents";
import { NowContext } from "@/widgets/clock";
import { canResume, LaunchFacts } from "./launch";
import { ChecksChip, ChecksFold, checksText, metricText, ScoresFold, SOURCE_LABEL } from "./Scores";

/* B8b: Run details' Scores and Checks folds (numbers and names only, each score labelled with its source). */

const SCORE: Score = {
  ts: "2026-11-20T12:00:00.000Z",
  source: "client",
  dataset_id: "calendar-v1",
  dataset_version: "v1",
  split: "holdout",
  metrics: { accuracy: 0.91234, n: 120 },
  checks: { parses: true, on_time: false },
  primary: "accuracy",
  direction: "higher",
  slice: "hard cases",
  artifact_path: "out/a.json",
  parsed_from: null,
};
const DASHBOARD: Score = {
  ...SCORE,
  source: "dashboard",
  dataset_id: "stage-end-checks",
  dataset_version: null,
  split: null,
  metrics: { pytest_passed: 1234, vitest_passed: 512, checks_passed: 2, checks_total: 3 },
  checks: { pytest: true, verify: false, e2e: true },
  primary: "checks_passed",
  slice: null,
  parsed_from: "run_output",
};
const COMMANDS: CheckCommand[] = [
  {
    index: 0,
    name: "install",
    check: false,
    argv: ["pnpm", "install", "--offline"],
    check_kind: null,
    exit_code: 0,
    timed_out: false,
    skipped: false,
    duration_ms: 3000,
    counts: {},
  },
  {
    index: 1,
    name: "pytest",
    check: true,
    argv: ["python", "-m", "pytest", "-q"],
    check_kind: "pytest",
    exit_code: 0,
    timed_out: false,
    skipped: false,
    duration_ms: 300_000,
    counts: { pytest_passed: 1234, pytest_skipped: 3 },
  },
  {
    index: 2,
    name: "verify",
    check: true,
    argv: ["pnpm", "verify"],
    check_kind: "verify",
    exit_code: 1,
    timed_out: false,
    skipped: false,
    duration_ms: 40_000,
    counts: { vitest_failed: 2, vitest_passed: 510 },
  },
  {
    index: 3,
    name: "e2e",
    check: true,
    argv: ["pnpm", "e2e"],
    check_kind: "e2e",
    exit_code: null,
    timed_out: false,
    skipped: true,
    duration_ms: 0,
    counts: {},
  },
];

// an older server's body: the same object without the B8b fields
const without = (body: object, keys: string[]) =>
  Object.fromEntries(Object.entries(body).filter(([key]) => !keys.includes(key)));

beforeEach(() => {
  localStorage.clear(); // the folds remember their open state
});

describe("the B8b schemas", () => {
  it("keeps a detail's scores, drops a malformed one, and reads an older server as no scores", () => {
    const body = runDetailBody({ scores: [SCORE, DASHBOARD], scores_total: 2 });
    const parsed = runDetailSchema.parse({ ...body, scores: [SCORE, { ...DASHBOARD, source: "forged" }] });
    expect(parsed.scores).toEqual([SCORE]);
    const older = without(body, ["scores", "scores_total", "holdout_counts"]);
    const old = runDetailSchema.parse(older);
    expect(old.scores).toEqual([]);
    expect(old.scores_total).toBe(0);
    expect(old.holdout_counts).toEqual([]);
  });

  it("reads a launch without B8b facts as an agent launch, and a script template with no models", () => {
    const older = without(launchItem(), ["kind", "checks_passed", "commands"]);
    const item = launchItemSchema.parse(older);
    expect(item.kind).toBe("agent");
    expect(item.checks_passed).toBeNull();
    expect(item.commands).toBeNull();
    const script = launchItemSchema.parse({
      ...launchItem(),
      kind: "script",
      checks_passed: false,
      commands: COMMANDS,
    });
    expect(script.commands?.map((c) => c.name)).toEqual(["install", "pytest", "verify", "e2e"]);
    const template = launchTemplateSchema.parse({
      id: "stage-end-checks",
      title: "Stage-end checks",
      version: "a".repeat(64),
      models: [],
      params: [],
      step: "stage-end-checks",
      may_run_commands: true,
      kind: "script",
    });
    expect(template.models).toEqual([]);
    expect(canResume({ ...launchItem({ status: "ended", end_reason: "completed" }), kind: "script" })).toBe(
      false,
    );
  });
});

describe("the Scores fold", () => {
  it("is closed by default with the metrics and checks summary", () => {
    render(<ScoresFold detail={runDetailBody({ scores: [SCORE, DASHBOARD], scores_total: 2 })} />);
    const toggle = screen.getByRole("button", { name: /Scores/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent("4 metrics · checks 2/3 pass");
    expect(screen.queryByText("script (self-reported)")).toBeNull(); // a closed fold holds nothing
  });

  it("labels every score with its source and shows numbers, names and check chips", async () => {
    render(
      <ScoresFold
        detail={runDetailBody({
          scores: [SCORE, DASHBOARD],
          scores_total: 2,
          holdout_counts: [{ dataset_id: "calendar-v1", dataset_version: "v1", holdout: 2 }],
        })}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: /Scores/ }));
    const rows = within(screen.getByRole("list", { name: "Scores, newest first" })).getAllByRole("listitem");
    expect(rows.map((r) => r.dataset["scoreSource"])).toEqual(["dashboard", "client"]); // newest first
    const [newest, older] = rows as [HTMLElement, HTMLElement];
    expect(within(newest).getByText(SOURCE_LABEL.dashboard)).toBeInTheDocument();
    expect(within(newest).getByText(/parsed from the run's own output/)).toBeInTheDocument();
    expect(within(newest).getByText("verify fail")).toBeInTheDocument();
    expect(within(older).getByText("script (self-reported)")).toBeInTheDocument();
    expect(within(older).getByText("0.9123")).toBeInTheDocument();
    expect(within(older).getByText("accuracy (higher is better)")).toBeInTheDocument();
    expect(within(older).getByText("on_time fail")).toBeInTheDocument();
    expect(screen.getByText(/Holdout uses: calendar-v1 v1 ×2/)).toBeInTheDocument();
  });

  it("shows a masked dataset as hidden and nothing at all without scores", async () => {
    const masked = { ...SCORE, dataset_id: null, slice: null, artifact_path: null };
    render(<ScoresFold detail={runDetailBody({ scores: [masked], scores_total: 1 })} />);
    await userEvent.click(screen.getByRole("button", { name: /Scores/ }));
    expect(screen.getByText("dataset hidden")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("hard cases");
    const { container } = render(<ScoresFold detail={runDetailBody()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("sums up and formats its numbers", () => {
    expect(scoresSummary([])).toBe("no scores");
    expect(scoresSummary([{ ...SCORE, checks: {} }])).toBe("2 metrics");
    expect(metricText(0.5)).toBe("0.5");
    expect(metricText(1234)).toBe("1234");
    expect(metricText(1 / 3)).toBe("0.3333");
  });
});

describe("the Checks fold and chip", () => {
  it("is open by default and lists each command's argv, result, time and counts", () => {
    render(
      <NowContext value={Date.parse("2026-11-20T12:00:00Z")}>
        <ChecksFold commands={COMMANDS} />
      </NowContext>,
    );
    const toggle = screen.getByRole("button", { name: /Checks/ });
    expect(toggle).toHaveAttribute("aria-expanded", "true"); // (its summary shows while closed)
    const pytest = screen.getByRole("row", { name: /pytest/ });
    expect(within(pytest).getByText("python -m pytest -q")).toBeInTheDocument();
    expect(within(pytest).getByText("exit 0")).toBeInTheDocument();
    expect(within(pytest).getByText("passed 1234 · skipped 3")).toBeInTheDocument();
    expect(within(screen.getByRole("row", { name: /verify/ })).getByText("exit 1")).toBeInTheDocument();
    expect(within(screen.getByRole("row", { name: /e2e/ })).getByText("skipped")).toBeInTheDocument();
    expect(within(screen.getByRole("row", { name: /install/ })).getByText("(setup)")).toBeInTheDocument();
    expect(checksText(COMMANDS)).toBe("1/3 checks pass");
  });

  it("renders nothing for an agent launch, and a pass or fail chip once the checks ended", () => {
    const { container } = render(<ChecksFold commands={null} />);
    expect(container).toBeEmptyDOMElement();
    const chip = render(<ChecksChip passed={null} />);
    expect(chip.container).toBeEmptyDOMElement();
    render(<ChecksChip passed={false} />);
    expect(screen.getByText("checks fail")).toBeInTheDocument();
  });

  it("hides turns, mode, denied calls and resume for a script launch", () => {
    const launch: NonNullable<RunLaunch> = {
      launch_id: "1b2c3d4e-0000-4000-8000-0000000000a1",
      template_id: "stage-end-checks",
      template_version: "a".repeat(64),
      launched_at: "2026-11-20T11:00:00.000Z",
      ended_at: "2026-11-20T12:00:00.000Z",
      status: "ended",
      stop_by: null,
      outcome: "fail",
      end_reason: "completed",
      num_turns: null,
      total_cost_usd: null,
      duration_ms: 3_600_000,
      is_error: null,
      subtype: null,
      denied: {},
      report_path: null,
      report_exists: null,
      base_commit: "b".repeat(40),
      permission_mode: null,
      max_turns: null,
      may_run_commands: true,
      resumed_from_launch: null,
      fix_round: 0,
      brief_path: null,
      slot: 6,
      ...NO_PIPELINE,
      kind: "script",
      checks_passed: false,
      commands: COMMANDS,
    };
    render(
      <NowContext value={Date.parse("2026-11-20T12:00:00Z")}>
        <LaunchFacts launch={launch} />
      </NowContext>,
    );
    expect(screen.queryByText("Turns")).toBeNull();
    expect(screen.queryByText("Mode")).toBeNull();
    expect(screen.queryByText(/tool calls denied/)).toBeNull();
    expect(screen.getByText(/the any-command class/)).toBeInTheDocument();
  });
});
