import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { NEXT_ACTIONS, type Advice, type LoopDetail, type OuterRecord as Outer } from "./api";
import { LoopBody } from "./LoopPage";
import { AdviceList, CeilingLines } from "./OuterLoop";
import { BANNED_WORDS, findIn, findOutsideFolds, RAW_ID } from "./scan";
import { FIXTURES, fixture, loopsHandlers, must } from "./testing";
import { ceilingText, MOVE_WORDS, movesText, NEXT_ACTION_WORDS } from "./words";

/* 5.2 D4 (plan §7): the outer loop on the loop page: the advice sentence (summary level), its suggested moves and the
 * "what I did next" picker (detail level, in a fold), and the free checks' lines next to the starting version. */

const OUTER = fixture("outer");
const ADVICE = must(OUTER.story.advice[0]);

function recorded(action: Outer["advice"][number]["action"] = null): Outer {
  return {
    recorded: true,
    advice: [{ advice_id: ADVICE.id, run_id: OUTER.run_id, sentence: ADVICE.sentence, action }],
  };
}

function renderOuter(patch: Partial<LoopDetail> = {}) {
  const { now } = FIXTURES.outer;
  return renderWithData(<LoopBody detail={{ ...OUTER, ...patch }} privacy="off" now={now} />);
}

describe("the advice", () => {
  it("one sentence at summary level, its moves in a fold, nothing raw outside folds", () => {
    renderOuter({ outer: recorded() });
    const list = screen.getByRole("region", { name: "Advice" });
    const item = must(list.querySelector('[data-advice="little_room"]'));
    expect(must(item.querySelector("[data-advice-text]"))).toHaveTextContent(
      "Little room: the starting version is within the noise of the best free check",
    );
    expect(item.querySelector("[data-advice-text]")?.closest("details")).toBeNull(); // summary level
    const moves = must(item.querySelector("[data-advice-moves]"));
    expect(moves.closest("details")).not.toBeNull(); // detail level
    expect(moves).toHaveTextContent("Suggested next: a harder task, a new input or stop.");
    expect(findOutsideFolds(document.body, RAW_ID)).toEqual([]);
    expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
  });

  it("no advice: no section", () => {
    renderWithData(<AdviceList detail={{ ...OUTER, story: { ...OUTER.story, advice: [] } }} />);
    expect(screen.queryByRole("region", { name: "Advice" })).toBeNull();
  });

  it("the picker offers exactly the fixed list and sends only the three fields", async () => {
    const posts: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ onPost: (route, body) => posts.push([route, body]) }));
    const user = userEvent.setup();
    renderOuter({ outer: recorded() });
    const fold = must(document.querySelector('[data-fold="advice-moves"]'));
    await user.click(within(fold as HTMLElement).getByText("Suggested next moves"));
    const pick = within(fold as HTMLElement).getByLabelText("What did you do next?");
    expect(
      within(pick)
        .getAllByRole("option")
        .map((o) => o.getAttribute("value")),
    ).toEqual(["", ...NEXT_ACTIONS]); // a blank "Choose…" first: nothing is recorded by default
    expect(
      within(pick)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["Choose…", ...NEXT_ACTIONS.map((a) => NEXT_ACTION_WORDS[a])]);
    expect(within(fold as HTMLElement).getByRole("button", { name: "Record" })).toBeDisabled();
    await user.selectOptions(pick, "changed_task");
    await user.click(within(fold as HTMLElement).getByRole("button", { name: "Record" }));
    expect(await within(fold as HTMLElement).findByRole("status")).toHaveTextContent(
      "Recorded: I changed the task.",
    );
    expect(posts).toEqual([
      ["next-action", { run_id: OUTER.run_id, advice_id: ADVICE.id, action: "changed_task" }],
    ]);
    expect(within(fold as HTMLElement).queryByLabelText("What did you do next?")).toBeNull();
  });

  it("an answer already recorded shows it, with no picker", () => {
    renderOuter({ outer: recorded("ran_again") });
    expect(document.querySelector("[data-next-action]")).toHaveTextContent("Recorded: I ran it again.");
    expect(screen.queryByLabelText("What did you do next?")).toBeNull();
  });

  it("advice the history has not recorded (or an older collector) offers no picker", () => {
    renderOuter({ outer: null });
    expect(screen.getByText("This advice is not in the loop's history yet.")).toBeInTheDocument();
    expect(screen.queryByLabelText("What did you do next?")).toBeNull();
  });

  it("a refused answer says so and keeps the picker", async () => {
    server.use(
      ...loopsHandlers({
        fail: { "next-action": { status: 409, error: "already recorded", message: "Already recorded." } },
      }),
    );
    const user = userEvent.setup();
    renderOuter({ outer: recorded() });
    await user.click(screen.getByText("Suggested next moves"));
    await user.selectOptions(screen.getByLabelText("What did you do next?"), "stopped");
    await user.click(screen.getByRole("button", { name: "Record" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByLabelText("What did you do next?")).toBeInTheDocument();
  });

  it("every move has its words, and a single move reads alone", () => {
    expect(Object.keys(MOVE_WORDS).sort()).toEqual(
      ["harder_task", "more_data", "new_input", "relabel_data", "stop"].sort(),
    );
    expect(movesText({ ...ADVICE, moves: ["stop"] })).toBe("Suggested next: stop.");
  });
});

/* 5.2 LX (user friction, 2026-11-30): the headroom warning and D4's "Above / Below the band" advice said the same thing
 * about the same score (one headroom() over the same re-runs). Only the advice shows, as it has the moves. */
describe("one warning per fact (LX)", () => {
  const BAND = {
    share: 0.9,
    low: 0.3,
    high: 0.7,
    state: "little_room",
    version: 1,
    baseline: true,
    direction: "max",
  };
  const band = (sentence: "above_band" | "below_band") => ({
    ...ADVICE,
    id: "abcdef0123456789",
    sentence,
    text: "Above the band: the starting version scores 0.90 on the check days, above the band of 0.30 to 0.70",
    numbers: { share: 0.9, low: 0.3, high: 0.7 },
    moves: ["harder_task", "stop"] satisfies Advice["moves"],
  });

  for (const sentence of ["above_band", "below_band"] as const) {
    it(`a ${sentence} advice hides the headroom warning; the advice and its moves stay`, () => {
      renderOuter({
        headroom: {
          ...BAND,
          state: sentence === "above_band" ? "little_room" : "too_hard",
        } as LoopDetail["headroom"],
        story: { ...OUTER.story, advice: [band(sentence)] },
      });
      expect(document.querySelector("[data-headroom]")).toBeNull();
      const item = must(document.querySelector(`[data-advice="${sentence}"]`));
      expect(must(item.querySelector("[data-advice-text]"))).toHaveTextContent("Above the band");
      expect(item.querySelector('[data-fold="advice-moves"]')).not.toBeNull();
    });
  }

  it("another advice (little room, from the free checks) keeps the headroom warning: a different fact", () => {
    renderOuter({ headroom: BAND as LoopDetail["headroom"] });
    expect(document.querySelector('[data-advice="little_room"]')).not.toBeNull();
    expect(document.querySelector("[data-headroom]")).toHaveTextContent("little room to show a gain");
  });

  it("the advice pill is a block above its fold, never an inline box inside the line", () => {
    renderOuter();
    const pill = must(document.querySelector("[data-advice-text]"));
    expect(pill.tagName).toBe("P");
    // (D9 P-17: the warning names a free check, so its one-line definition sits between the pill and the fold)
    const next = pill.nextElementSibling;
    const fold = next?.matches("[data-free-check-defined]") === true ? next.nextElementSibling : next;
    expect(fold?.matches('[data-fold="advice-moves"]')).toBe(true);
  });
});

describe("D9 P-17: what a free check is, said once on the page", () => {
  const DEFINED =
    "A free check is a simple rule with no AI and no cost, scored on the same check questions as the starting version.";

  it("under the advice that first names it, and not again next to the free checks' lines", () => {
    renderOuter({ chart: OUTER.chart });
    const defined = [...document.querySelectorAll("[data-free-check-defined]")];
    expect(defined.map((d) => d.textContent)).toEqual([DEFINED]);
    expect(must(defined[0]).previousElementSibling?.matches("[data-advice-text]")).toBe(true);
  });

  it("next to the free checks' lines when no advice names it", () => {
    renderWithData(<CeilingLines detail={{ ...OUTER, story: { ...OUTER.story, advice: [] } }} />);
    const section = screen.getByRole("region", { name: "Free checks" });
    expect([...section.querySelectorAll("[data-free-check-defined]")].map((d) => d.textContent)).toEqual([
      DEFINED,
    ]);
  });
});

describe("the free checks", () => {
  it("lines next to the starting version's score on check items", () => {
    renderWithData(<CeilingLines detail={OUTER} />);
    const lines = within(screen.getByRole("region", { name: "Free checks" })).getAllByRole("listitem");
    expect(lines.map((l) => l.textContent)).toEqual([
      "Starting version 1: 0.600 on the check questions.",
      "Free check 1 of 2 (add_only): 0.600 on the check questions (no AI, no cost).",
      "Free check 2 of 2 (first_number): 0.200 on the check questions (no AI, no cost).",
    ]);
  });

  it("at privacy semi and full the names are not served: the lines say the number only", () => {
    const masked = OUTER.chart.ceilings.map((c) => ({ ...c, name: null }));
    renderWithData(<CeilingLines detail={{ ...OUTER, chart: { ...OUTER.chart, ceilings: masked } }} />);
    const text = screen.getByRole("region", { name: "Free checks" }).textContent;
    expect(text).toContain("Free check 1 of 2: 0.600");
    expect(text).not.toContain("add_only");
  });

  it("each status reads in plain words", () => {
    const row = must(OUTER.chart.ceilings[0]);
    expect(ceilingText({ ...row, status: "waiting", score: null }, 2, "check questions")).toBe(
      "Free check 1 of 2 (add_only): not run yet (it runs before any paid step).",
    );
    expect(ceilingText({ ...row, status: "failed", score: null }, 2, "check questions")).toBe(
      "Free check 1 of 2 (add_only): gave no result.",
    );
    expect(ceilingText({ ...row, status: "not_free", score: null }, 2, "check questions")).toBe(
      "Free check 1 of 2 (add_only): not used (its result named a model call or a cost).",
    );
  });

  it("a loop without free checks shows no section", () => {
    renderWithData(<CeilingLines detail={fixture("approved")} />);
    expect(screen.queryByRole("region", { name: "Free checks" })).toBeNull();
  });
});
