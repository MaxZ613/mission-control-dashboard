import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { PresenceError, setPresenceSigner, type PresenceSigner } from "@/security/presenceSigner";
import { LOOP_SUMMARY } from "@/agents/summaryFixtures";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { BANNED_WORDS, findIn } from "./scan";
import { loopPinSchema, type LoopPin } from "./api";
import { effectiveStart, headroomFor, SetupDialog } from "./SetupDialog";
import {
  loopsHandlers,
  optionsBody,
  pinBody,
  PIN_NEW,
  PIN_OLD,
  preparedLoopBody,
  REPO_CAL,
  REPO_PIPE,
  SETUP_LEAD,
} from "./testing";

/* Plan §8.3: guided setup, four steps with safe defaults, every field typed, ending at the Hello summary. */

function signerWith(sign: PresenceSigner["sign"]): PresenceSigner {
  return {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign,
  };
}

afterEach(() => {
  setPresenceSigner(null);
});

function open(onClose: () => void = () => undefined) {
  return renderWithData(<SetupDialog privacy="off" onClose={onClose} />);
}

async function toBudgets(user: ReturnType<typeof userEvent.setup>) {
  await screen.findByRole("radio", { name: "mc-loop-calendar" });
  await user.click(screen.getByRole("button", { name: "Next" }));
  await screen.findByRole("combobox", { name: "Pin the grader at" });
  await user.click(screen.getByRole("button", { name: "Next" }));
  await screen.findByRole("spinbutton", { name: "Tries" });
}

describe("step 1: the loop repo", () => {
  it("lists the launch repos; one without a loop.json says what is missing and can't be picked", async () => {
    open();
    const dialog = await screen.findByRole("dialog", { name: "New loop" });
    expect(within(dialog).getByRole("heading", { name: "Step 1 of 4: Loop repo" })).toBeInTheDocument();
    expect(dialog).toContainElement(document.activeElement as HTMLElement); // Radix traps the focus inside
    const calendar = await screen.findByRole("radio", { name: "mc-loop-calendar" });
    expect(calendar).toBeChecked(); // the safe default: the first usable repo
    expect(calendar).toHaveAccessibleDescription("Schedules your day to match your calendar (counts days)");
    const broken = screen.getByRole("radio", { name: "notes" });
    expect(broken).toBeDisabled();
    expect(broken).toHaveAccessibleDescription("No loop.json at the newest commit: this repo is not a loop.");
    expect(within(dialog).getByRole("listitem", { current: "step" })).toHaveTextContent("1. Loop repo");
  });

  it("no free text anywhere: every field is a radio, a select or a number", async () => {
    const user = userEvent.setup();
    open();
    await screen.findByRole("radio", { name: "mc-loop-calendar" });
    expect(screen.queryAllByRole("textbox")).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("combobox", { name: "Pin the grader at" });
    expect(screen.queryAllByRole("textbox")).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("spinbutton", { name: "Tries" });
    expect(screen.queryAllByRole("textbox")).toEqual([]);
    expect(document.querySelectorAll("textarea")).toHaveLength(0);
    expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
  });

  it("Cancel and Escape close it", async () => {
    let closed = 0;
    const user = userEvent.setup();
    open(() => (closed += 1));
    await screen.findByRole("radio", { name: "mc-loop-calendar" });
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await user.keyboard("{Escape}");
    expect(closed).toBe(2);
  });

  it("no launch repos: it says where to add one", async () => {
    server.use(...loopsHandlers({ options: { ...(await import("./testing")).optionsBody(), repos: [] } }));
    open();
    expect(await screen.findByText(/No launch repos yet/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
  });
});

describe("step 2: pin the grader", () => {
  it("shows the commit (never typed), the grader files and how many changed since the last approved pin", async () => {
    const asked: Record<string, unknown>[] = [];
    server.use(...loopsHandlers({ pin: (body) => (asked.push(body), pinBody()) }));
    const user = userEvent.setup();
    open();
    await user.click(await screen.findByRole("radio", { name: "mc-loop-pipeline" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    const select = await screen.findByRole("combobox", { name: "Pin the grader at" });
    expect(screen.getByRole("heading", { name: "Step 2 of 4: Grader pin" })).toHaveFocus();
    expect(
      within(select)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual([
      "Grader as of 1 h ago (newest) · 11111111",
      "Grader as of 3 d ago (the last approved pin) · 22222222",
    ]);
    expect(
      screen.getByText("Grader changed since the last approved pin: 1 file (immutable/eval.py)."),
    ).toBeInTheDocument();
    expect(within(screen.getByRole("list", { name: "Grader files" })).getAllByRole("listitem")).toHaveLength(
      4,
    );
    await user.selectOptions(select, PIN_OLD);
    await waitFor(() => {
      expect(asked.at(-1)).toEqual({ repo: REPO_PIPE, commit: PIN_OLD, privacy: "off" });
    });
    expect(asked[0]).toEqual({ repo: REPO_PIPE, privacy: "off" });
  });

  it("the first pin lists every file; a loop that runs agent code says so", async () => {
    server.use(
      ...loopsHandlers({
        pin: () =>
          pinBody({
            changed: null,
            last_pin: null,
            loop: { ...pinBody().loop, runs_candidate_code: true },
          }),
      }),
    );
    const user = userEvent.setup();
    open();
    await screen.findByRole("radio", { name: "mc-loop-calendar" });
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(
      await screen.findByText("First pin of this loop: every grader file is listed below (4 files)."),
    ).toBeInTheDocument();
    expect(screen.getByText(/This loop runs code written by an agent/)).toBeInTheDocument();
  });

  it("a grader that can't be read says so and blocks Next", async () => {
    server.use(
      ...loopsHandlers({
        fail: { pin: { status: 400, message: "the grader has a link in it", error: "bad grader" } },
      }),
    );
    const user = userEvent.setup();
    open();
    await screen.findByRole("radio", { name: "mc-loop-calendar" });
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("the grader has a link in it");
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
  });
});

describe("step 2: start from (S5) and the pin labels", () => {
  const APPROVED = "3".repeat(40);
  const V3 =
    "rules = v3 (approved, 0.412 unseen); grader: eval baseline 81060f3 (eval: one pool over every...)";
  const ORIGINAL = "original rules; grader: eval baseline 81060f3 (eval: one pool over every...)";
  const approvedPin = (over: Partial<LoopPin> = {}): LoopPin =>
    pinBody({
      commits: [
        { commit: PIN_NEW, age_s: 3_600, label: ORIGINAL, same_as_approved: false },
        { commit: APPROVED, age_s: 7_200, label: V3, same_as_approved: true },
      ],
      approved: { commit: APPROVED, version: 3, unseen: 0.412 },
      start_default: "approved",
      ...over,
    });

  async function toPin(user: ReturnType<typeof userEvent.setup>) {
    await screen.findByRole("radio", { name: "mc-loop-calendar" });
    await user.click(screen.getByRole("button", { name: "Next" }));
    return screen.findByRole("combobox", { name: "Pin the grader at" });
  }

  it("each pin option carries its label, and the chosen pin's label is shown under it", async () => {
    server.use(...loopsHandlers({ pin: () => approvedPin() }));
    const user = userEvent.setup();
    open();
    const select = await toPin(user);
    expect(
      within(select)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual([
      `Grader as of 1 h ago (newest) · 11111111 · ${ORIGINAL}`,
      `Grader as of 2 h ago · 33333333 · ${V3}`,
    ]);
    expect(document.querySelector("[data-pin-label]")).toHaveTextContent(`This commit: ${ORIGINAL}.`);
    expect(screen.queryAllByRole("textbox")).toEqual([]);
    expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
  });

  it("defaults to the approved version when its rules differ, and sends the choice", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(
      ...loopsHandlers({ pin: () => approvedPin(), onPost: (route, body) => bodies.push([route, body]) }),
    );
    const user = userEvent.setup();
    open();
    await toPin(user);
    const group = screen.getByRole("group", { name: "Start from" });
    const approved = within(group).getByRole("radio", { name: "Approved version 3 (default)" });
    const asIs = within(group).getByRole("radio", { name: "The pinned commit as is" });
    expect(approved).toBeChecked();
    expect(asIs).not.toBeChecked();
    expect(approved).toHaveAccessibleDescription(
      "Its rules on this grader (it scored 0.412 on the unseen days).",
    );
    expect(asIs).toHaveAccessibleDescription("Its own rules (original rules).");
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(await screen.findByRole("button", { name: "Prepare the summary" }));
    await screen.findByRole("heading", { name: "Step 4 of 4: Approve" });
    expect(bodies.find(([r]) => r === "prepare")?.[1]).toMatchObject({ pin: PIN_NEW, start: "approved" });
  });

  it("the pinned commit as is can be chosen instead, and another pin goes back to its own default", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(
      ...loopsHandlers({
        pin: (body) =>
          body["commit"] === APPROVED
            ? approvedPin({ commit: APPROVED, start_default: "pin" })
            : approvedPin(),
        onPost: (route, body) => bodies.push([route, body]),
      }),
    );
    const user = userEvent.setup();
    open();
    const select = await toPin(user);
    await user.click(screen.getByRole("radio", { name: "The pinned commit as is" }));
    expect(screen.getByRole("radio", { name: "The pinned commit as is" })).toBeChecked();
    // the approved commit itself as the pin: its rules are the approved ones, so there is nothing to choose
    await user.selectOptions(select, APPROVED);
    await waitFor(() => {
      expect(document.querySelector("[data-start-from]")).toHaveTextContent(
        "Start from: this pinned commit as is. Its rules are approved version 3's.",
      );
    });
    expect(screen.queryByRole("group", { name: "Start from" })).toBeNull();
    expect(document.querySelector("[data-pin-label]")).toHaveTextContent(`This commit: ${V3}.`);
    await user.selectOptions(select, PIN_NEW);
    await waitFor(() => {
      expect(screen.getByRole("radio", { name: "Approved version 3 (default)" })).toBeChecked();
    });
    await user.click(screen.getByRole("radio", { name: "The pinned commit as is" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await user.click(await screen.findByRole("button", { name: "Prepare the summary" }));
    await screen.findByRole("heading", { name: "Step 4 of 4: Approve" });
    expect(bodies.find(([r]) => r === "prepare")?.[1]).toMatchObject({ pin: PIN_NEW, start: "pin" });
  });

  it("a changed pin never shows the previous pin's label or choice while its own answer comes", async () => {
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    const NEW_LABEL = "rules: new; grader: eval baseline 81060f3";
    server.use(
      ...loopsHandlers({
        pin: async (body) => {
          const commits = [
            { commit: PIN_NEW, age_s: 3_600, label: ORIGINAL, same_as_approved: false },
            { commit: PIN_OLD, age_s: 9_000, label: NEW_LABEL, same_as_approved: false },
          ];
          if (body["commit"] !== PIN_OLD) return approvedPin({ commits });
          await held;
          return approvedPin({ commit: PIN_OLD, commits, start_default: "pin" });
        },
      }),
    );
    const user = userEvent.setup();
    open();
    const select = await toPin(user);
    await user.click(screen.getByRole("radio", { name: "The pinned commit as is" }));
    expect(document.querySelector("[data-pin-label]")).toHaveTextContent(ORIGINAL);
    await user.selectOptions(select, PIN_OLD);
    // while the new answer comes: none of the previous pin's label, choice or Next
    await waitFor(() => {
      expect(document.querySelector("[data-pin-label]")).toBeNull();
    });
    expect(screen.queryByRole("group", { name: "Start from" })).toBeNull();
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
    release();
    await waitFor(() => {
      expect(document.querySelector("[data-pin-label]")).toHaveTextContent(`This commit: ${NEW_LABEL}.`);
    });
    // its own default (the pin as is), not the choice made for the previous pin
    expect(screen.getByRole("radio", { name: "The pinned commit as is (default)" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "Approved version 3" })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Next" })).toBeEnabled();
  });

  it("the headroom shown is the chosen start's, never the other start's", async () => {
    server.use(
      ...loopsHandlers({
        pin: () =>
          approvedPin({
            headroom: { low: 0.3, high: 0.7, share: 0.85, state: "little_room" },
            headrooms: {
              approved: { low: 0.3, high: 0.7, share: 0.85, state: "little_room" },
              pin: { low: 0.3, high: 0.7, share: 0.64, state: "inside" },
            },
          }),
      }),
    );
    const user = userEvent.setup();
    open();
    await toPin(user);
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("spinbutton", { name: "Tries" });
    expect(document.querySelector("[data-headroom]")).toHaveTextContent(
      "This loop has little room to show a gain: this version already scores 0.850 on the check days.",
    );
    expect(document.querySelector("[data-headroom]")).not.toHaveTextContent("0.640");
    await user.click(screen.getByRole("button", { name: "Back" }));
    await user.click(await screen.findByRole("radio", { name: "The pinned commit as is" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("spinbutton", { name: "Tries" });
    expect(document.querySelector("[data-headroom]")).toHaveTextContent(
      "Room to show a gain: this version scored 0.640 on the check days in an earlier run, inside 0.300 to 0.700.",
    );
    expect(document.querySelector("[data-headroom]")).not.toHaveTextContent("0.850");
  });

  it("an approved start without a measured share says it is measured at setup", async () => {
    server.use(
      ...loopsHandlers({
        pin: () =>
          approvedPin({
            headrooms: {
              approved: { low: 0.3, high: 0.7, share: null, state: null },
              pin: { low: 0.3, high: 0.7, share: 0.64, state: "inside" },
            },
          }),
      }),
    );
    const user = userEvent.setup();
    open();
    await toPin(user);
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("spinbutton", { name: "Tries" });
    expect(document.querySelector("[data-headroom]")).toHaveTextContent(
      "Room to show a gain: measured at setup.",
    );
  });

  it("without an approved version there is no choice and no label line from an older collector", async () => {
    server.use(...loopsHandlers({ pin: () => pinBody() }));
    const user = userEvent.setup();
    open();
    await toPin(user);
    expect(screen.queryByRole("group", { name: "Start from" })).toBeNull();
    expect(document.querySelector("[data-start-from]")).toBeNull();
    expect(document.querySelector("[data-pin-label]")).toBeNull();
  });

  it("an approved version whose number is not known is named as such", async () => {
    server.use(
      ...loopsHandlers({
        pin: () => approvedPin({ approved: { commit: APPROVED, version: null, unseen: null } }),
      }),
    );
    const user = userEvent.setup();
    open();
    await toPin(user);
    const approved = screen.getByRole("radio", { name: "The approved version (default)" });
    expect(approved).toBeChecked();
    expect(approved).toHaveAccessibleDescription("Its rules on this grader.");
  });

  it("the start choice survives the schema: an older collector's pin (no S5 fields) reads as the pin as is", () => {
    const old = { ...pinBody() } as Record<string, unknown>;
    delete old["approved"];
    delete old["start_default"];
    old["commits"] = [{ commit: PIN_NEW, age_s: 1 }];
    const parsed = loopPinSchema.parse(old);
    expect(parsed.approved).toBeNull();
    expect(parsed.start_default).toBe("pin");
    expect(parsed.commits[0]).toEqual({ commit: PIN_NEW, age_s: 1, label: null, same_as_approved: null });
    expect(effectiveStart(parsed, "approved")).toBe("pin"); // nothing approved: the pin as is, whatever was picked
    expect(parsed.headrooms).toBeNull();
    expect(headroomFor(parsed, "pin")).toEqual(parsed.headroom); // an older collector's one headroom
  });
});

describe("step 3: budgets", () => {
  it("safe defaults from the loop, each with a one-line explanation and its bounds", async () => {
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    expect(screen.getByRole("heading", { name: "Step 3 of 4: Budgets" })).toHaveFocus();
    expect(screen.getByRole("spinbutton", { name: "Tries" })).toHaveValue(10);
    expect(screen.getByRole("spinbutton", { name: "Tries" })).toHaveAccessibleDescription(
      /^How many tries .* From 1 to 50\.$/,
    );
    expect(screen.getByRole("combobox", { name: "Best of" })).toHaveValue("1");
    expect(screen.getByRole("spinbutton", { name: "Cost cap (dollars)" })).toHaveValue(8);
    expect(screen.getByRole("spinbutton", { name: "Stop after rejections in a row" })).toHaveValue(4);
    expect(
      screen.getByRole("spinbutton", { name: "Stop after rejections in a row" }),
    ).toHaveAccessibleDescription(
      /^The loop stops after this many versions in a row are rejected by the rules/,
    );
    // C9 U-12: best of N's help says the loop's own unit
    expect(screen.getByRole("combobox", { name: "Best of" })).toHaveAccessibleDescription(
      /only the best on the check days goes on\./,
    );
    expect(screen.getByRole("combobox", { name: "Writer model" })).toHaveValue("sonnet");
    // review M4: the grader model is part of the pinned grader, shown and never chosen here
    expect(screen.queryByRole("combobox", { name: "Grader model" })).toBeNull();
    expect(document.querySelector("[data-grader-model]")).toHaveTextContent(
      /^Grader model: haiku\. It is part of the pinned grader/,
    );
    expect(screen.getByText(/Time limit per loop: 4 h/)).toBeInTheDocument();
  });

  it("best of 3 warns about the time limit; out-of-range numbers are pulled back into bounds", async () => {
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    await user.selectOptions(screen.getByRole("combobox", { name: "Best of" }), "3");
    expect(screen.getByText(/Best of 3 tries 3 versions each time/)).toBeInTheDocument();
    const tries = screen.getByRole("spinbutton", { name: "Tries" });
    await user.clear(tries);
    await user.type(tries, "99");
    await user.tab();
    expect(tries).toHaveValue(50);
    // review L-g: the pull-back is said, in a live region the field points at
    expect(screen.getByText("Tries set to 50: the most allowed.")).toHaveAttribute("role", "status");
    expect(tries).toHaveAccessibleDescription(/From 1 to 50\. Tries set to 50: the most allowed\.$/);
  });

  it("Prepare sends only typed values, then shows the Hello summary whose first line is the setup's cost", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ onPost: (route, body) => bodies.push([route, body]) }));
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    const cap = screen.getByRole("spinbutton", { name: "Cost cap (dollars)" });
    await user.clear(cap);
    await user.type(cap, "12.5");
    await user.tab();
    await user.click(screen.getByRole("button", { name: "Prepare the summary" }));
    expect(await screen.findByRole("heading", { name: "Step 4 of 4: Approve" })).toBeInTheDocument();
    expect(bodies.find(([r]) => r === "prepare")?.[1]).toEqual({
      repo: REPO_CAL,
      pin: PIN_NEW,
      iterations: 10,
      best_of: 1,
      cost_cap_usd: 12.5,
      plateau: 4,
      repeats: 1, // S5 fix round L4: no approved version, so no `start` (an older collector would refuse it)
      models: { proposer: "sonnet", eval: "haiku" },
      privacy: "off",
    });
    const lead = document.querySelector("[data-summary-lead]");
    expect(lead).toHaveTextContent(SETUP_LEAD);
    // second review R-I-1 (5.2 SF1 took back the C9 U-16 fold): the headline once, and every line open below it
    expect(document.querySelectorAll("[data-summary-headline]")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: /^Full summary/ })).toBeNull();
    expect(screen.getByRole("region", { name: "Loop launch summary" })).toBeVisible();
    expect(screen.getByRole("region", { name: "Loop launch summary" })).toHaveTextContent("Grader pin");
  });

  it("5.2 SF1: a real-format loop launch's Hello step shows its limits and cost open, with no Full summary fold", async () => {
    // the collector's full shape (agents/summaryFixtures.ts), whose first line is not the cost: the limits and the
    // estimate are only in the grouped view, so a fold would put what Hello approves behind a click (R-I-1)
    server.use(...loopsHandlers({ preparedLoop: preparedLoopBody({ summary: LOOP_SUMMARY }) }));
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    await user.click(screen.getByRole("button", { name: "Prepare the summary" }));
    expect(await screen.findByRole("heading", { name: "Step 4 of 4: Approve" })).toBeInTheDocument();
    expect(document.querySelector("[data-summary-headline]")).not.toBeNull();
    expect(screen.queryByRole("button", { name: /^Full summary/ })).toBeNull();
    const region = screen.getByRole("region", { name: "Loop launch summary" });
    expect(region).toBeVisible();
    for (const words of [
      "cost cap $8.00; time limit 4 h",
      "setup about $0.65; each try at most about $0.71",
      "Grader pin",
      "Writer rules",
    ])
      expect(region).toHaveTextContent(words);
  });
});

describe("step 3: readable gains (RG)", () => {
  it("runs per version: 1 by default; 3 sends repeats 3 and the estimate counts the unseen part 3 times", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ onPost: (route, body) => bodies.push([route, body]) }));
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    const runs = screen.getByRole("combobox", { name: "Runs per version" });
    expect(runs).toHaveAccessibleDescription(/add the day-by-day check\.$/);
    expect(runs).toHaveValue("1");
    expect(runs).toHaveAccessibleDescription(/scored on the unseen days; each one's score is their average/);
    expect(screen.getByRole("option", { name: "1 (one run on the unseen days)" })).toBeInTheDocument();
    expect(runs).not.toHaveTextContent(/\bitems\b/); // review L3: the loop's noun, not "items"
    expect(document.querySelector("[data-cost-estimate]")).toHaveTextContent(
      "Estimate (list prices): setup about $0.65 (noise re-runs $0.36); each try at most about $0.71, of which $0.05 is the unseen days (1 × $0.05).",
    );
    await user.selectOptions(runs, "3");
    expect(document.querySelector("[data-cost-estimate]")).toHaveTextContent(
      "Estimate (list prices): setup about $0.74 (noise re-runs $0.36); each try at most about $0.80, of which $0.14 is the unseen days (3 × $0.05).",
    );
    expect(document.querySelector("[data-paired-warning]")).toBeNull(); // 12 unseen days are enough
    await user.click(screen.getByRole("button", { name: "Prepare the summary" }));
    await screen.findByRole("heading", { name: "Step 4 of 4: Approve" });
    expect(bodies.find(([r]) => r === "prepare")?.[1]).toMatchObject({ repeats: 3 });
  });

  it("DR: the runs per version start at the repo's own default, and a change is what is sent", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(
      ...loopsHandlers({
        pin: () => pinBody({ defaults: { ...pinBody().defaults, repeats: 2 } }),
        onPost: (route, body) => bodies.push([route, body]),
      }),
    );
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    const runs = screen.getByRole("combobox", { name: "Runs per version" });
    expect(runs).toHaveValue("2");
    expect(document.querySelector("[data-cost-estimate]")).toHaveTextContent("(2 × $0.05)");
    await user.click(screen.getByRole("button", { name: "Prepare the summary" }));
    await screen.findByRole("heading", { name: "Step 4 of 4: Approve" });
    expect(bodies.find(([r]) => r === "prepare")?.[1]).toMatchObject({ repeats: 2 });
  });

  it("DR: changing the start from the repo's default sends the new number", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(
      ...loopsHandlers({
        pin: () => pinBody({ defaults: { ...pinBody().defaults, repeats: 2 } }),
        onPost: (route, body) => bodies.push([route, body]),
      }),
    );
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    await user.selectOptions(screen.getByRole("combobox", { name: "Runs per version" }), "1");
    await user.click(screen.getByRole("button", { name: "Prepare the summary" }));
    await screen.findByRole("heading", { name: "Step 4 of 4: Approve" });
    expect(bodies.find(([r]) => r === "prepare")?.[1]).toMatchObject({ repeats: 1 });
  });

  it("K comes from the pin: a pin with 5 check re-runs counts 5 in the setup estimate", async () => {
    server.use(...loopsHandlers({ pin: () => pinBody({ reruns: 5 }) }));
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    expect(document.querySelector("[data-cost-estimate]")).toHaveTextContent(
      "Estimate (list prices): setup about $0.89 (noise re-runs $0.60); each try at most about $0.71, of which $0.05 is the unseen days (1 × $0.05).",
    );
  });

  it("a collector without repeats: no select, and 1 is sent", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(
      ...loopsHandlers({
        options: { ...optionsBody(), bounds: { ...optionsBody().bounds, repeats: [1, 1] } },
        onPost: (route, body) => bodies.push([route, body]),
      }),
    );
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    expect(screen.queryByRole("combobox", { name: "Runs per version" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Prepare the summary" }));
    await screen.findByRole("heading", { name: "Step 4 of 4: Approve" });
    expect(bodies.find(([r]) => r === "prepare")?.[1]).toMatchObject({ repeats: 1 });
  });

  it("fewer than 5 unseen items: more than one run warns that no version could pass", async () => {
    server.use(
      ...loopsHandlers({
        pin: () => pinBody({ loop: { ...pinBody().loop, splits: { practice: 16, check: 8, unseen: 4 } } }),
      }),
    );
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    expect(document.querySelector("[data-paired-warning]")).toBeNull();
    await user.selectOptions(screen.getByRole("combobox", { name: "Runs per version" }), "2");
    expect(document.querySelector("[data-paired-warning]")).toHaveTextContent(
      "Only 4 unseen days: with more than one run per version, the day-by-day check needs at least 5, so no version could pass. Use 1 run per version or add unseen days.",
    );
  });

  it("headroom: unknown says it is measured at setup; a known share inside is said; outside warns", async () => {
    const user = userEvent.setup();
    const first = open();
    await toBudgets(user);
    expect(document.querySelector("[data-headroom]")).toHaveTextContent(
      "Room to show a gain: measured at setup. The loop page warns if this version scores under 0.300 or over 0.700 on the check days.",
    );
    first.unmount();
    server.use(
      ...loopsHandlers({
        pin: () => pinBody({ headroom: { low: 0.3, high: 0.7, share: 0.64, state: "inside" } }),
      }),
    );
    const second = open();
    await toBudgets(user);
    expect(document.querySelector("[data-headroom]")).toHaveTextContent(
      "Room to show a gain: this version scored 0.640 on the check days in an earlier run, inside 0.300 to 0.700.",
    );
    second.unmount();
    server.use(
      ...loopsHandlers({
        pin: () => pinBody({ headroom: { low: 0.3, high: 0.7, share: 0.85, state: "little_room" } }),
      }),
    );
    open();
    await toBudgets(user);
    expect(document.querySelector("[data-headroom]")).toHaveTextContent(
      "This loop has little room to show a gain: this version already scores 0.850 on the check days. Use harder days or a smaller model.",
    );
  });
});

describe("step 4: Windows Hello", () => {
  it("approve signs and commits; the dialog says the loop is starting", async () => {
    const bodies: string[] = [];
    server.use(...loopsHandlers({ onPost: (route) => bodies.push(route) }));
    setPresenceSigner(signerWith(() => Promise.resolve("c2ln")));
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    await user.click(screen.getByRole("button", { name: "Prepare the summary" }));
    await user.click(await screen.findByRole("button", { name: "Approve with Windows Hello" }));
    expect(
      await screen.findByText("The loop is starting. It shows in the Loops list in a moment."),
    ).toBeInTheDocument();
    expect(bodies.filter((r) => r === "prepare" || r === "commit")).toEqual(["prepare", "commit"]);
  });

  it("Back from the summary returns to the budgets; without Hello on, approving is off", async () => {
    server.use(...loopsHandlers({ preparedLoop: preparedLoopBody({ presence: false }) }));
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    await user.click(screen.getByRole("button", { name: "Prepare the summary" }));
    expect(await screen.findByRole("button", { name: "Approve with Windows Hello" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByRole("spinbutton", { name: "Tries" })).toBeInTheDocument();
  });

  it("a refused prepare is said in one line and stays on the budgets", async () => {
    server.use(
      ...loopsHandlers({
        fail: { prepare: { status: 409, message: "two loops are running already", error: "loop cap" } },
      }),
    );
    const user = userEvent.setup();
    open();
    await toBudgets(user);
    await user.click(screen.getByRole("button", { name: "Prepare the summary" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("two loops are running already");
    expect(screen.getByRole("spinbutton", { name: "Tries" })).toBeInTheDocument();
  });
});
