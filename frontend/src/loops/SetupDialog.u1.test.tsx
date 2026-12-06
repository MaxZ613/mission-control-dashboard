import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import type { PrivacyLevel } from "@/widgets/privacy";
import type { LoopPin } from "./api";
import { GOAL_HIDDEN, goalOnSetup, SetupDialog, START_MISSING } from "./SetupDialog";
import { loopsHandlers, pinBody, PIN_NEW, REPO_CAL, REPO_PIPE } from "./testing";

/* 5.2 U1: S-3 on the setup screens (plan §11) and "start from the live version" (plan §4) in guided setup. */

const CAL_GOAL = "Schedules your day to match your calendar";
const PIPE_GOAL = "Writes small dashboard steps that pass their hidden tests";

describe("S-3: the loop goal on the setup screens", () => {
  for (const [privacy, shown] of [
    ["off", true],
    ["semi", false],
    ["full", false],
  ] as const) {
    it(`privacy ${privacy}: the goal is ${shown ? "shown" : "hidden"} on the repo step`, async () => {
      renderWithData(<SetupDialog privacy={privacy} onClose={() => undefined} />);
      const calendar = await screen.findByRole("radio", { name: "mc-loop-calendar" });
      const dialog = screen.getByRole("dialog", { name: "New loop" });
      if (shown) {
        expect(calendar).toHaveAccessibleDescription(`${CAL_GOAL} (counts days)`);
        expect(dialog).toHaveTextContent(PIPE_GOAL);
      } else {
        expect(calendar).toHaveAccessibleDescription(`${GOAL_HIDDEN} (counts days)`);
        expect(dialog).not.toHaveTextContent(CAL_GOAL);
        expect(dialog).not.toHaveTextContent(PIPE_GOAL);
      }
    });
  }

  it("the goal never reaches the later steps at semi (the pin answer carries it too)", async () => {
    const user = userEvent.setup();
    renderWithData(<SetupDialog privacy="semi" onClose={() => undefined} />);
    await screen.findByRole("radio", { name: "mc-loop-calendar" });
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("combobox", { name: "Pin the grader at" });
    expect(screen.getByRole("dialog", { name: "New loop" })).not.toHaveTextContent(CAL_GOAL);
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("spinbutton", { name: "Tries" });
    expect(screen.getByRole("dialog", { name: "New loop" })).not.toHaveTextContent(CAL_GOAL);
  });

  it("goalOnSetup: a missing goal at privacy off reads 'A loop'", () => {
    const cases: [string | null, PrivacyLevel, string][] = [
      ["G", "off", "G"],
      [null, "off", "A loop"],
      ["G", "semi", GOAL_HIDDEN],
      [null, "full", GOAL_HIDDEN],
    ];
    for (const [goal, privacy, want] of cases) expect(goalOnSetup(goal, privacy)).toBe(want);
  });
});

describe("start from the live version (the history's button)", () => {
  const APPROVED = "3".repeat(40);
  // the pin's own default is "pin"; the history asks for the live version ("approved" in the start route)
  const pin = (): LoopPin =>
    pinBody({
      commits: [
        { commit: PIN_NEW, age_s: 3_600, label: "original rules; grader: eval", same_as_approved: false },
        { commit: APPROVED, age_s: 7_200, label: "rules = v3; grader: eval", same_as_approved: true },
      ],
      approved: { commit: APPROVED, version: 3, unseen: 0.412 },
      start_default: "pin",
    });

  it("opens on the asked repo with the live version chosen, and sends start: approved", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ pin, onPost: (route, body) => bodies.push([route, body]) }));
    const user = userEvent.setup();
    renderWithData(
      <SetupDialog privacy="off" initialRepo={REPO_PIPE} initialStart="approved" onClose={() => undefined} />,
    );
    expect(await screen.findByRole("radio", { name: "mc-loop-pipeline" })).toBeChecked();
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("combobox", { name: "Pin the grader at" });
    const group = screen.getByRole("group", { name: "Start from" });
    expect(within(group).getByRole("radio", { name: "Approved version 3" })).toBeChecked();
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(await screen.findByRole("button", { name: "Prepare the summary" }));
    await screen.findByRole("heading", { name: "Step 4 of 4: Approve" });
    expect(bodies.find(([r]) => r === "prepare")?.[1]).toMatchObject({ repo: REPO_PIPE, start: "approved" });
  });

  it("the user can still pick the pinned commit as is", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ pin, onPost: (route, body) => bodies.push([route, body]) }));
    const user = userEvent.setup();
    renderWithData(
      <SetupDialog privacy="off" initialRepo={REPO_CAL} initialStart="approved" onClose={() => undefined} />,
    );
    await screen.findByRole("radio", { name: "mc-loop-calendar" });
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("combobox", { name: "Pin the grader at" });
    expect(screen.getByRole("radio", { name: "Approved version 3" })).toBeChecked();
    await user.click(screen.getByRole("radio", { name: "The pinned commit as is (default)" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(await screen.findByRole("button", { name: "Prepare the summary" }));
    await screen.findByRole("heading", { name: "Step 4 of 4: Approve" });
    expect(bodies.find(([r]) => r === "prepare")?.[1]).toMatchObject({ start: "pin" });
  });

  it("another repo picked in step 1 drops the asked-for start (it was asked for this loop's repo only)", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ pin, onPost: (route, body) => bodies.push([route, body]) }));
    const user = userEvent.setup();
    renderWithData(
      <SetupDialog privacy="off" initialRepo={REPO_CAL} initialStart="approved" onClose={() => undefined} />,
    );
    await user.click(await screen.findByRole("radio", { name: "mc-loop-pipeline" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("combobox", { name: "Pin the grader at" });
    expect(screen.getByRole("radio", { name: "The pinned commit as is (default)" })).toBeChecked();
    expect(document.querySelector("[data-start-missing]")).toBeNull();
  });

  it("where the pin offers no live version, one line says so and the pin starts as is (never refused)", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ onPost: (route, body) => bodies.push([route, body]) }));
    const user = userEvent.setup();
    renderWithData(
      <SetupDialog privacy="off" initialRepo={REPO_CAL} initialStart="approved" onClose={() => undefined} />,
    );
    await screen.findByRole("radio", { name: "mc-loop-calendar" });
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("combobox", { name: "Pin the grader at" });
    expect(screen.queryByRole("group", { name: "Start from" })).toBeNull();
    expect(document.querySelector("[data-start-missing]")).toHaveTextContent(START_MISSING);
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(await screen.findByRole("button", { name: "Prepare the summary" }));
    await screen.findByRole("heading", { name: "Step 4 of 4: Approve" });
    expect(bodies.find(([r]) => r === "prepare")?.[1]).not.toHaveProperty("start"); // an older collector never sees it
  });
});
