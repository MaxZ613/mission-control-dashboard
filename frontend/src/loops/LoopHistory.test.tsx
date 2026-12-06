import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import type { PrivacyLevel } from "@/widgets/privacy";
import raw from "./__fixtures__/lineage.json";
import { lineageSchema, NOT_RECORDED, type Lineage, type LoopDetail } from "./api";
import { buildHistory, foldLine } from "./lineageTree";
import { MAX_INDENT } from "./LoopHistory";
import { LoopBody } from "./LoopPage";
import { LoopsSection, useLoopNav } from "./LoopsSection";
import {
  appearance,
  entry,
  FIXTURE_ROWS,
  FIXTURES,
  lineageBody,
  lineageId,
  loopsHandlers,
  must,
  promotionBody,
  REPO_CAL,
  REPO_PIPE,
} from "./testing";
import { HISTORY_WORDS } from "./words";

/* 5.2 U1 (plan §4): the loop page's version history from the lasting lineage. */

function renderHistory(
  lineage: Lineage | null,
  {
    privacy = "off",
    onStartFrom,
    detail: over = {},
    bodies,
  }: {
    privacy?: PrivacyLevel;
    onStartFrom?: (repo: string) => void;
    detail?: Partial<LoopDetail>;
    bodies?: Record<string, unknown>[];
  } = {},
) {
  server.use(
    ...loopsHandlers({
      ...(lineage === null
        ? { fail: { lineage: { status: 503, message: "no", error: "history" } } }
        : { lineage }),
      onLineage: (body) => {
        bodies?.push(body);
      },
    }),
  );
  const { detail, now } = FIXTURES.approved;
  const d: LoopDetail = { ...detail, promotion: promotionBody(), ...over };
  return renderWithData(<LoopBody detail={d} privacy={privacy} now={now} onStartFrom={onStartFrom} />);
}

async function section(): Promise<HTMLElement> {
  const head = await screen.findByRole("heading", { name: /^Version history/ });
  return must(head.closest<HTMLElement>("[data-history]"), "the history section");
}

async function loaded(): Promise<HTMLElement> {
  const s = await section();
  await waitFor(() => {
    expect(s.querySelector("[data-history-count]")).not.toBeNull();
  });
  return s;
}

function liveChips(s: HTMLElement): string[] {
  const line = within(s).getByRole("list", { name: HISTORY_WORDS.liveLine });
  return within(line)
    .getAllByRole("listitem")
    .map((li) => li.textContent);
}

function node(s: HTMLElement, id: string): HTMLElement {
  return must(s.querySelector<HTMLElement>(`[data-version-id="${id}"]`), `the node ${id}`);
}

/** A three-version line: 1 (was live) -> 2 (was live) -> 3 (live). */
function threeLine(): Lineage {
  return lineageBody([
    entry(3, { parent: 2, state: "active", was_active: true }),
    entry(2, { parent: 1, state: "retired", was_active: true }),
    entry(1, { state: "retired", was_active: true, edit: null }),
  ]);
}

describe("the version history: tidy cases", () => {
  it("asks for the page's repo at the page's privacy level", async () => {
    const bodies: Record<string, unknown>[] = [];
    renderHistory(threeLine(), { privacy: "semi", bodies });
    await loaded();
    expect(bodies).toEqual([{ repo: REPO_CAL, privacy: "semi" }]);
  });

  it("is absent when the detail names no repo (no promotion from an older collector)", () => {
    renderHistory(threeLine(), { detail: { promotion: null } });
    expect(screen.queryByRole("heading", { name: /^Version history/ })).toBeNull();
  });

  it("a three-version line: the count at a glance, the live line oldest first with state and best check", async () => {
    renderHistory(threeLine());
    const s = await loaded();
    expect(s.querySelector("h4")).toHaveTextContent("Version history · 3 versions");
    expect(liveChips(s)).toEqual([
      "Version 1 · was live · best 0.600 on check days",
      "Version 2 · was live · best 0.600 on check days",
      "Version 3 · live · best 0.600 on check days",
    ]);
    // the tree is a fold, closed by default
    const tree = must(s.querySelector<HTMLDetailsElement>('[data-fold="history-tree"]'));
    expect(tree.open).toBe(false);
    expect(within(tree).getByText("All 3 versions")).toBeInTheDocument();
  });

  it("the tree is a list with aria-level per version; each child is indented one step under its parent", async () => {
    renderHistory(threeLine());
    const s = await loaded();
    const tree = within(s).getByRole("list", { name: HISTORY_WORDS.treeLabel, hidden: true });
    const items = [...tree.querySelectorAll<HTMLElement>(":scope > li")];
    expect(items.map((li) => li.getAttribute("aria-level"))).toEqual(["1", "2", "3"]);
    expect(items.map((li) => li.dataset["indent"])).toEqual(["0", "1", "2"]);
    expect(s).not.toHaveTextContent("from version"); // within the drawn indent, the shape says it
  });

  it("past the deepest indent a version names the version it came from, so the shape still reads", async () => {
    const chain = Array.from({ length: MAX_INDENT + 3 }, (_, i) =>
      entry(i + 1, { parent: i === 0 ? null : i, state: i === MAX_INDENT + 2 ? "active" : "candidate" }),
    );
    renderHistory(lineageBody(chain));
    const s = await loaded();
    const deep = (n: number) => node(s, lineageId(n));
    expect(deep(MAX_INDENT + 1).dataset["indent"]).toBe(String(MAX_INDENT));
    expect(deep(MAX_INDENT + 1)).not.toHaveTextContent("from version");
    expect(deep(MAX_INDENT + 2).dataset["indent"]).toBe(String(MAX_INDENT));
    expect(deep(MAX_INDENT + 2)).toHaveTextContent(`(from version ${String(MAX_INDENT + 1)};`);
    expect(deep(MAX_INDENT + 3)).toHaveTextContent(`(from version ${String(MAX_INDENT + 2)};`);
  });

  it("past the deepest indent a turn-down fold names its version; within it, it does not", async () => {
    const chain = Array.from({ length: MAX_INDENT + 2 }, (_, i) =>
      entry(i + 1, { parent: i === 0 ? null : i }),
    );
    const deepest = MAX_INDENT + 2;
    renderHistory(
      lineageBody([
        ...chain,
        entry(50, { parent: deepest, state: "rejected" }),
        entry(51, { parent: 1, state: "rejected" }),
      ]),
    );
    const s = await loaded();
    const summaries = [...s.querySelectorAll('[data-fold="turned-down"] > summary')].map(
      (x) => x.textContent,
    );
    // tree order: each fold right after its own version (version 1's first, before its line goes on)
    expect(summaries).toEqual(["1 turned down", `1 turned down (from version ${String(deepest)})`]);
    const items = [
      ...s.querySelectorAll<HTMLElement>('[aria-label="All versions, by where each came from"] > li'),
    ];
    expect(items[1]?.dataset["turnedDown"]).toBe(""); // the fold of version 1 is the next row after it
  });

  it("the live line is never folded away, even through a version replaced by a newer card", async () => {
    // v2 carded, v3 built on it and carded (v2 superseded: "rejected"), v3 went live
    const lineage = lineageBody([
      entry(3, { parent: 2, state: "active", was_active: true }),
      entry(2, { parent: 1, state: "rejected", decision: "superseded" }),
      entry(1, { state: "retired", was_active: true, edit: null }),
    ]);
    renderHistory(lineage);
    const s = await loaded();
    expect(s.querySelector('[data-fold="turned-down"]')).toBeNull();
    expect(node(s, lineageId(3)).closest("details[data-fold='turned-down']")).toBeNull();
    expect(liveChips(s)).toEqual([
      "Version 1 · was live · best 0.600 on check days",
      "Version 2 · replaced by a newer card · best 0.600 on check days",
      "Version 3 · live · best 0.600 on check days",
    ]);
  });

  it("a turned-down version says who turned it down", async () => {
    renderHistory(
      lineageBody([
        entry(2, { parent: 1, state: "rejected", decision: "gate" }),
        entry(3, { parent: 1, state: "rejected", decision: "user" }),
        entry(4, { parent: 1, state: "rejected", decision: "superseded" }),
        entry(5, { parent: 1, state: "rejected", decision: NOT_RECORDED }),
        entry(1, { state: "active", was_active: true }),
      ]),
    );
    const s = await loaded();
    const word = (n: number) =>
      node(s, lineageId(n)).querySelector("[data-node-text]")?.textContent.split(" · ")[1];
    expect([2, 3, 4, 5].map(word)).toEqual([
      "turned down by a check",
      "turned down by you",
      "replaced by a newer card",
      "turned down",
    ]);
  });

  it("a branch with two turned-down children folds them per parent; the kept child stays in view", async () => {
    const lineage = lineageBody([
      entry(4, { parent: 1, state: "candidate" }),
      entry(3, { parent: 1, state: "rejected", decision: "gate" }),
      entry(2, { parent: 1, state: "rejected", decision: "user" }),
      entry(1, { state: "active", was_active: true }),
    ]);
    renderHistory(lineage);
    const s = await loaded();
    const folds = s.querySelectorAll<HTMLDetailsElement>('[data-fold="turned-down"]');
    expect(folds).toHaveLength(1);
    const fold = must(folds[0]);
    expect(fold.open).toBe(false);
    expect(fold.querySelector("summary")).toHaveTextContent("2 turned down");
    expect(fold).toContainElement(node(s, lineageId(2)));
    expect(fold).toContainElement(node(s, lineageId(3)));
    expect(fold).not.toContainElement(node(s, lineageId(4)));
    expect(node(s, lineageId(2))).toHaveTextContent("Version 2 · turned down by you");
    // two branches under version 1 (the candidate and the fold): both indented one step
    expect(node(s, lineageId(4)).dataset["indent"]).toBe("1");
    expect(must(node(s, lineageId(1)).parentElement).querySelector("[data-turned-down]")).toHaveAttribute(
      "data-indent",
      "1",
    );
  });

  it("a version that appears in two runs is one node with two appearances", async () => {
    const shared = entry(1, {
      state: "active",
      was_active: true,
      appearances: [
        appearance({ run_id: "run-a", number: 1, status: "start", proposed_at: 100 }),
        appearance({
          run_id: "run-b",
          number: 1,
          status: "start",
          proposed_at: 900,
          scores: { train: 0.7, dev: 0.65, holdout: 0.6 },
        }),
      ],
    });
    renderHistory(lineageBody([entry(2, { parent: 1, state: "rejected" }), shared]));
    const s = await loaded();
    expect(s.querySelectorAll(`[data-version-id="${shared.id}"]`)).toHaveLength(1);
    expect(node(s, shared.id)).toHaveTextContent("Version 1 · live · best 0.650 on check days (in 2 runs;");
    expect(s.querySelector("h4")).toHaveTextContent("2 versions");
  });

  it("a number two runs both used names its run, as the A/B pickers number runs", async () => {
    renderHistory(
      lineageBody([
        entry(2, { run: "b", appearances: [appearance({ run_id: "run-b", number: 2, proposed_at: 500 })] }),
        entry(2, { run: "a", appearances: [appearance({ run_id: "run-a", number: 2, proposed_at: 100 })] }),
        entry(5, { appearances: [appearance({ run_id: "run-a", number: 5, proposed_at: 200 })] }),
      ]),
    );
    const s = await loaded();
    expect(node(s, lineageId(2, "a"))).toHaveTextContent(/^Version 2 \(run 1\) · /);
    expect(node(s, lineageId(2, "b"))).toHaveTextContent(/^Version 2 \(run 2\) · /);
    expect(node(s, lineageId(5))).toHaveTextContent(/^Version 5 · /); // its number is its own: no run named
  });

  // U1 fix round (screen check): the tree's root read "Version 1 (run 3)" above run 1's and run 2's versions, so the
  // newest run seemed to come first. A version is named by the run that made it, never a later appearance.
  it("a start version in runs 1, 2 and 3 is named by run 1, says 'in 3 runs', and the live line never goes back in runs", async () => {
    const start = entry(1, {
      state: "retired",
      was_active: true,
      appearances: [
        // served newest first, as the collector may: the later appearances come before the one that made it
        appearance({ run_id: "run-c", number: 1, status: "start", proposed_at: 3_000 }),
        appearance({ run_id: "run-b", number: 1, status: "start", proposed_at: 2_000 }),
        appearance({ run_id: "run-a", number: 1, status: "start", proposed_at: 1_000 }),
      ],
    });
    const twoB = entry(2, {
      run: "b",
      parent: start.id,
      state: "retired",
      was_active: true,
      appearances: [appearance({ run_id: "run-b", number: 2, proposed_at: 2_100 })],
    });
    const twoC = entry(2, {
      run: "c",
      parent: twoB.id,
      state: "active",
      was_active: true,
      appearances: [appearance({ run_id: "run-c", number: 2, proposed_at: 3_100 })],
    });
    const twoA = entry(2, {
      parent: start.id,
      state: "rejected",
      decision: "gate",
      appearances: [appearance({ run_id: "run-a", number: 2, proposed_at: 1_100 })],
    });
    // a fourth run numbered from 1 again, so "Version 1" needs its run named (names show only where numbers collide)
    const oneD = entry(1, {
      run: "d",
      state: "rejected",
      decision: "gate",
      appearances: [appearance({ run_id: "run-d", number: 1, proposed_at: 4_000 })],
    });
    renderHistory(lineageBody([oneD, twoC, twoA, twoB, start]));
    const s = await loaded();
    expect(node(s, start.id)).toHaveTextContent(/^Version 1 \(run 1\) · was live · .*\(in 3 runs/);
    const chips = liveChips(s);
    expect(chips.map((c) => c.split(" · ")[0])).toEqual([
      "Version 1 (run 1)",
      "Version 2 (run 2)",
      "Version 2 (run 3)",
    ]);
    const runs = chips.map((c) => Number(/\(run (\d+)\)/.exec(c)?.[1]));
    expect(runs).toEqual([...runs].sort((x, y) => x - y)); // oldest to newest: never a later run before an earlier one
  });

  it("a run whose times were never recorded gets no number (its place in time is unknown), never 'run 3'", async () => {
    const old = entry(1, {
      run: "m",
      state: "retired",
      was_active: NOT_RECORDED,
      appearances: [appearance({ run_id: "run-m", number: 1, status: "start", proposed_at: NOT_RECORDED })],
    });
    const nowStart = entry(1, {
      parent: old.id,
      state: "active",
      was_active: true,
      appearances: [appearance({ run_id: "run-a", number: 1, status: "start", proposed_at: 1_000 })],
    });
    const lost = entry(1, {
      run: "x",
      state: "rejected",
      appearances: [appearance({ run_id: NOT_RECORDED, number: 1, proposed_at: NOT_RECORDED })],
    });
    renderHistory(lineageBody([lost, nowStart, old]));
    const s = await loaded();
    expect(liveChips(s).map((c) => c.split(" · ")[0])).toEqual([
      "Version 1 (run time not recorded)",
      "Version 1 (run 1)",
    ]);
    expect(node(s, lost.id)).toHaveTextContent(/^Version 1 \(run not recorded\) · /);
  });

  it('fields the record never had say "not recorded"', async () => {
    const lineage = lineageBody([
      entry(2, {
        parent: NOT_RECORDED,
        state: "rejected",
        edit: NOT_RECORDED,
        appearances: [appearance({ number: 2, scores: NOT_RECORDED, proposed_at: NOT_RECORDED })],
      }),
      entry(1, { state: "retired", was_active: NOT_RECORDED, edit: null }),
    ]);
    renderHistory(lineage, { onStartFrom: vi.fn() });
    const s = await loaded();
    const two = node(s, lineageId(2));
    expect(two).toHaveTextContent("Version 2 · turned down · check score not recorded");
    expect(two).toHaveTextContent("edit not recorded");
    expect(two).toHaveTextContent("parent not recorded");
    const one = node(s, lineageId(1));
    expect(one).toHaveTextContent("Version 1 · earlier version · best 0.600 on check days");
    expect(within(one).queryByRole("button")).toBeNull(); // never a start from a version not known to have been live
    // said once for the tree (not on every old version): how many, and that none can be a start
    expect(s.querySelector("[data-history-unknown-live]")).toHaveTextContent(HISTORY_WORDS.unknownLive(1));
    expect(HISTORY_WORDS.unknownLive(1)).toContain("it can't be a start");
    expect(HISTORY_WORDS.unknownLive(5)).toContain("For 5 older versions");
    expect(within(s).getByText(HISTORY_WORDS.noLive)).toBeInTheDocument();
  });

  it("a version not scored on the check items says so (not 0, not undefined)", async () => {
    renderHistory(
      lineageBody([
        entry(1, {
          state: "rejected",
          appearances: [appearance({ status: "crashed", scores: { train: null, dev: null, holdout: null } })],
        }),
      ]),
    );
    const s = await loaded();
    expect(node(s, lineageId(1))).toHaveTextContent("Version 1 · turned down · not scored on check days");
  });

  it("on a 'min' loop the best check score is the lowest", async () => {
    const d = FIXTURES.approved.detail;
    renderHistory(
      lineageBody([
        entry(1, {
          appearances: [
            appearance({ run_id: "run-a", scores: { train: 1, dev: 0.4, holdout: null } }),
            appearance({ run_id: "run-b", scores: { train: 1, dev: 0.3, holdout: null } }),
          ],
        }),
      ]),
      { detail: { loop: { ...d.loop, direction: "min" } } },
    );
    const s = await loaded();
    expect(node(s, lineageId(1))).toHaveTextContent("best 0.300 on check days");
  });

  it("start-from: offered on the live version, disabled with the reason on one that was live, absent elsewhere", async () => {
    const onStartFrom = vi.fn();
    const lineage = lineageBody([
      entry(5, { parent: 4, state: "candidate" }),
      entry(4, { parent: 3, state: "active", was_active: true }),
      entry(3, { parent: 1, state: "retired", was_active: true }),
      entry(2, { parent: 1, state: "rejected" }),
      entry(1, { state: "retired", was_active: false, edit: null }),
      entry(6, { parent: 4, state: "approved" }),
    ]);
    const user = userEvent.setup();
    renderHistory(lineage, { onStartFrom });
    const s = await loaded();
    const live = within(s).getByRole("button", { name: "Start a new run from version 4" });
    await user.click(live);
    expect(onStartFrom).toHaveBeenCalledExactlyOnceWith(REPO_CAL);
    // the version that was live before: a disabled button that says why
    const was = within(node(s, lineageId(3))).getByRole("button", { name: "Start a new run from version 3" });
    expect(was).toBeDisabled();
    expect(was).toHaveAccessibleDescription(HISTORY_WORDS.startNotLive(3));
    // the live one's start is the summary's button only (no repeat in the tree); the rest have none
    for (const n of [1, 2, 4, 5, 6]) expect(within(node(s, lineageId(n))).queryByRole("button")).toBeNull();
    expect(within(s).getAllByRole("button", { hidden: true })).toHaveLength(2);
  });

  it("without a start handler (the page outside the Loops card) there is no start button at all", async () => {
    renderHistory(threeLine());
    const s = await loaded();
    expect(within(s).queryAllByRole("button", { hidden: true })).toEqual([]);
  });

  it("a long live line folds its middle into a count; the tree still holds every version", async () => {
    const line = [1, 2, 3, 4, 5, 6, 7].map((n) =>
      entry(n, {
        parent: n === 1 ? null : n - 1,
        state: n === 7 ? "active" : "retired",
        was_active: true,
      }),
    );
    renderHistory(lineageBody(line));
    const s = await loaded();
    expect(liveChips(s)).toEqual([
      "Version 1 · was live · best 0.600 on check days",
      "3 more",
      "Version 5 · was live · best 0.600 on check days",
      "Version 6 · was live · best 0.600 on check days",
      "Version 7 · live · best 0.600 on check days",
    ]);
    expect(s.querySelectorAll("[data-version-id]")).toHaveLength(7);
  });

  it("a failed read says the history could not be read", async () => {
    renderHistory(null);
    expect(await screen.findByRole("alert")).toHaveTextContent(HISTORY_WORDS.unreadable);
  });

  it("an empty history says nothing is recorded; a history that can't be read says that instead", async () => {
    const { unmount } = renderHistory(lineageBody([], { history_incomplete: true }));
    const s = await loaded();
    expect(s).toHaveTextContent(HISTORY_WORDS.empty);
    expect(s.querySelector("[data-history-incomplete]")).toHaveTextContent(HISTORY_WORDS.incomplete);
    unmount();
    renderHistory(lineageBody([], { readable: false }));
    const unreadable = await section();
    await waitFor(() => {
      expect(unreadable).toHaveTextContent(HISTORY_WORDS.unreadable);
    });
    expect(unreadable.querySelector("[data-history-count]")).toBeNull(); // no "0 versions" beside "could not be read"
  });

  it("the same numbers and labels at every privacy level, and never an id, a commit or a tree hash", async () => {
    const texts: string[] = [];
    for (const privacy of ["off", "semi", "full"] as const) {
      const { unmount } = renderHistory(threeLine(), { privacy });
      const s = await loaded();
      must(s.querySelector<HTMLDetailsElement>('[data-fold="history-tree"]')).open = true;
      const text = s.textContent;
      for (const e of threeLine().entries) {
        const [commit = "", tree = ""] = e.id.split(":");
        expect(text).not.toContain(commit.slice(0, 7));
        expect(text).not.toContain(tree.slice(0, 7));
      }
      texts.push(text);
      unmount();
    }
    expect(new Set(texts).size).toBe(1);
  });
});

describe("start-from through the Loops card", () => {
  it("the loop page's start button opens guided setup on the page's repo", async () => {
    resetStores();
    mockApi();
    useLoopNav.setState({ open: null, n: 0, last: null, mounted: 0 });
    const approved = { ...FIXTURES.approved.detail, promotion: promotionBody({ repo: REPO_PIPE }) };
    server.use(
      ...loopsHandlers({
        rows: FIXTURE_ROWS,
        details: [approved],
        lineage: lineageBody([entry(5, { state: "active", was_active: true })], { repo: REPO_PIPE }),
      }),
    );
    const user = userEvent.setup();
    renderApp(<LoopsSection />);
    useLoopNav.getState().show(approved.run_id);
    await user.click(await screen.findByRole("button", { name: "Start a new run from version 5" }));
    const dialog = await screen.findByRole("dialog", { name: "New loop" });
    expect(await within(dialog).findByRole("radio", { name: "mc-loop-pipeline" })).toBeChecked();
  });
});

describe("the tree model", () => {
  it("a parent cycle loses no version: each becomes reachable from a root", () => {
    const model = buildHistory(
      lineageBody([entry(1, { parent: 2 }), entry(2, { parent: 1 }), entry(3, { parent: null })]),
    );
    expect(model.placed).toBe(3);
    expect(model.roots.map((r) => r.entry.number)).toEqual([3, 1]);
  });

  it("a version whose parent is not in the answer (archived or cut) is a root", () => {
    const model = buildHistory(lineageBody([entry(9, { parent: 4 }), entry(10, { parent: 9 })]));
    expect(model.roots.map((r) => r.entry.number)).toEqual([9]);
    expect(model.roots[0]?.children.map((c) => c.entry.number)).toEqual([10]);
  });

  it("the live line's root comes first among the roots", () => {
    const model = buildHistory(
      lineageBody([entry(1), entry(2, { state: "active" }), entry(3, { parent: 2 })]),
    );
    expect(model.roots.map((r) => r.entry.number)).toEqual([2, 1]);
    expect(model.liveLine.map((e) => e.number)).toEqual([2]);
  });

  it("the live version missing from the answer says so instead of a line", async () => {
    renderHistory(lineageBody([entry(2)], { active: lineageId(99) }));
    const s = await loaded();
    expect(s).toHaveTextContent(HISTORY_WORDS.liveMissing);
  });

  it("foldLine keeps short lines whole and folds long ones to start, count, newest three", () => {
    const line = [1, 2, 3, 4, 5].map((n) => entry(n));
    expect(foldLine(line)).toHaveLength(5);
    const long = [...line, entry(6)];
    expect(foldLine(long).map((x) => ("between" in x ? `+${String(x.between)}` : x.number))).toEqual([
      1,
      "+2",
      4,
      5,
      6,
    ]);
  });
});

describe("the version history: realistic (the demo's calendar lineage after a go-live)", () => {
  const lineage = lineageSchema.parse(raw.lineage);

  it("parses through the app's schema: 41 versions over 3 runs, numbers that overlap, 6 archived", () => {
    expect(lineage.entries).toHaveLength(41);
    const runs = new Set(lineage.entries.flatMap((e) => e.appearances.map((a) => a.run_id)));
    expect(runs.size).toBe(3);
    const numbers = lineage.entries.map((e) => e.number);
    expect(new Set(numbers).size).toBeLessThan(numbers.length);
    expect(lineage.archived_count).toBe(6);
  });

  it("nothing is lost: every version is in the tree exactly once, folded or not", async () => {
    expect(buildHistory(lineage).placed).toBe(41);
    renderHistory(lineage, { onStartFrom: vi.fn() });
    const s = await loaded();
    const ids = [...s.querySelectorAll<HTMLElement>("[data-version-id]")].map((n) => n.dataset["versionId"]);
    expect(ids).toHaveLength(41);
    expect(new Set(ids).size).toBe(41);
    // the folds' counts plus the versions in view add up to the whole
    const folds = [...s.querySelectorAll<HTMLDetailsElement>('[data-fold="turned-down"]')];
    const folded = folds.reduce(
      (sum, f) => sum + Number(/^(\d+) turned down/.exec(f.querySelector("summary")?.textContent ?? "")?.[1]),
      0,
    );
    const inFolds = folds.reduce(
      (sum, f) => sum + f.querySelectorAll(":scope > ul > [data-version-id]").length,
      0,
    );
    expect(folded).toBe(inFolds);
    expect(s.querySelector("h4")).toHaveTextContent("Version history · 47 versions");
    expect(s.querySelector('[data-fold="history-tree"] > summary')).toHaveTextContent("41 of 47 versions");
    expect(s.querySelector("[data-history-archived]")).toHaveTextContent(HISTORY_WORDS.archived(6));
  });

  it("the default view fits: the live line folded to five chips, the tree and every turn-down fold closed", async () => {
    renderHistory(lineage, { onStartFrom: vi.fn() });
    const s = await loaded();
    expect(liveChips(s)).toEqual([
      "Version 1 (run time not recorded) · earlier version · best 0.416 on check days",
      "3 more",
      "Version 28 · earlier version · best 0.578 on check days",
      "Version 1 (run 1) · was live · best 0.600 on check days",
      "Version 2 (run 2) · live · best 0.650 on check days",
    ]);
    for (const d of s.querySelectorAll<HTMLDetailsElement>("details")) expect(d.open).toBe(false);
    // the superseded live version: a disabled start with the reason; the live one: the summary's start
    expect(within(s).getByRole("button", { name: "Start a new run from version 2" })).toBeEnabled();
    const was = within(s).getByRole("button", { name: "Start a new run from version 1", hidden: true });
    expect(was).toBeDisabled();
  });

  it("each overlapping number names its run, and the runs read as the A/B pickers number them", async () => {
    renderHistory(lineage);
    const s = await loaded();
    const names = [...s.querySelectorAll("[data-node-text]")].map((n) => n.textContent.split(" · ")[0]);
    for (const run of [1, 2]) expect(names).toContain(`Version 2 (run ${String(run)})`);
    // the migrated run's times were never recorded: no run number that would read as the newest run
    expect(names).toContain("Version 2 (run time not recorded)");
    expect(names.filter((n) => n?.includes("(run 3)"))).toEqual([]);
    expect(names).toContain("Version 30"); // only the migrated run reached 30: no run named
  });
});
