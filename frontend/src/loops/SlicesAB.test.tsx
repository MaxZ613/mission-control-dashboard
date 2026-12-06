import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { sha256Hex } from "@/api/agentsSigner";
import { DataProvider } from "@/api/DataProvider";
import {
  PresenceError,
  presenceMessage,
  setPresenceSigner,
  type PresencePurpose,
  type PresenceSigner,
} from "@/security/presenceSigner";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { loopDetailSchema, type ABView, type LoopDetail } from "./api";
import { LoopBody } from "./LoopPage";
import { BANNED_WORDS, findIn } from "./scan";
import { AB_WORDS, abDefaultPair, abGroups, abOptionText, abRunLabel, SLICE_WORDS } from "./SlicesAB";
import { rejectReason } from "./words";
import {
  abBody,
  FIXTURES,
  fixture,
  loopsHandlers,
  must,
  preparedABBody,
  promotionBody,
  REPO_CAL,
  VERSION_A,
  VERSION_B,
} from "./testing";

/* 5.2 D5: declared slices (weakness counts, undeclared ones counted), the cost/score trade-off table and A/B on the
 * loop page. A/B signs under its own Hello purpose (mc-ab-v1); every scoring is a look; the answer is the collector's
 * words for the loop's one better / worse / within-the-noise rule. */

function recorder() {
  const signed: [PresencePurpose, Uint8Array][] = [];
  const signer: PresenceSigner = {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign: (purpose, message) => {
      signed.push([purpose, message]);
      return Promise.resolve("c2ln");
    },
  };
  setPresenceSigner(signer);
  return signed;
}

afterEach(() => {
  setPresenceSigner(null);
});

const SLICED = fixture("slices");

function renderSliced(patch: Partial<LoopDetail> = {}, privacy: "off" | "semi" | "full" = "off") {
  const { now } = FIXTURES.slices;
  return renderWithData(<LoopBody detail={{ ...SLICED, ...patch }} privacy={privacy} now={now} />);
}

function renderAB(ab: ABView | null = abBody()) {
  return renderSliced({ ab, promotion: promotionBody() }, "semi");
}

function panel(): HTMLElement {
  return must(document.querySelector<HTMLElement>("[data-ab]"), "the A/B panel");
}

describe("declared slices", () => {
  it("the fixture loop has a slice-guard turn-down, two undeclared slices and weakness per version", () => {
    expect(SLICED.slices?.count).toBe(3);
    expect(SLICED.slices_ignored).toBe(2);
    expect(SLICED.feed.some((f) => /rejected by the rules: made slice 2 of 3 worse by/.test(f.text))).toBe(
      true,
    );
    expect(SLICED.weakness.map((w) => w.version)).toEqual([1, 2, 3]);
  });

  it("shows the newest weakness count and the undeclared slices, names only when the collector sent them", () => {
    renderSliced();
    const section = screen.getByRole("region", { name: "Weak spots" });
    const newest = must(SLICED.weakness.at(-1));
    // 5.2 UV: the count is the weak spots fold's summary; the detail lists the weak ones (no second count)
    const summary = must(document.querySelector('[data-trust-part="slices"] [data-trust-line]'));
    expect(summary).toHaveTextContent(
      `${String(newest.weak)} of ${String(newest.of)} watched spots weak in version ${String(newest.version)}, the newest version scored on the ${SLICED.labels.check}.`,
    );
    expect(section).toHaveTextContent(SLICE_WORDS.weakList(newest.version, SLICED.labels.check));
    expect(section).not.toHaveTextContent(/Weakest:/);
    expect(section).toHaveTextContent(SLICE_WORDS.ignored(2));
    expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
  });

  it("a version's turn-down line names its slice at privacy off and keeps the index otherwise (L5)", () => {
    expect(SLICED.slices?.names).toEqual(["add", "sub", "mul"]);
    expect(rejectReason(SLICED, 2)).toBe("it made sub worse");
    const masked = { ...SLICED, slices: { ...must(SLICED.slices), names: null } };
    expect(rejectReason(masked, 2)).toBe("it made spot 2 of 3 worse");
    expect(rejectReason({ ...SLICED, slices: null }, 2)).toBe("it made one watched spot worse");
    renderSliced();
    const cell = must(document.querySelector<HTMLElement>('[data-judged="2"]'), "version 2's line");
    expect(cell).toHaveTextContent(/rejected by the rules: it made sub worse/);
    // the stored feed line keeps the index (rendering only)
    expect(SLICED.feed.some((f) => f.text.includes("made slice 2 of 3 worse"))).toBe(true);
  });

  it("at semi and full the collector sends no names, and none is shown", () => {
    const masked = { ...SLICED.slices, names: null } as LoopDetail["slices"];
    renderSliced({ slices: masked }, "semi");
    const section = screen.getByRole("region", { name: "Weak spots" });
    expect(section.textContent).not.toMatch(/\b(add|sub|mul)\b/);
  });

  it("a detail from before D5 parses with the defaults and shows nothing new", () => {
    const dropped = new Set(["slices", "slices_ignored", "weakness", "tradeoff", "ab"]);
    const raw = Object.fromEntries(Object.entries(fixture("mid-loop")).filter(([k]) => !dropped.has(k)));
    const parsed = loopDetailSchema.parse(raw);
    expect([parsed.slices, parsed.slices_ignored, parsed.weakness, parsed.tradeoff, parsed.ab]).toEqual([
      null,
      0,
      [],
      null,
      null,
    ]);
    const { now } = FIXTURES["mid-loop"];
    renderWithData(<LoopBody detail={parsed} privacy="off" now={now} />);
    expect(screen.queryByRole("region", { name: "Weak spots" })).toBeNull();
    expect(document.querySelector("[data-ab]")).toBeNull();
  });

  it("the trade-off table lists cost per run and the check score per version, in a fold", () => {
    renderSliced();
    const fold = must(document.querySelector('[data-fold="tradeoff"]'));
    const t = must(SLICED.tradeoff);
    expect(fold.querySelectorAll("[data-tradeoff]")).toHaveLength(t.points.length);
    // 5.2 UV: the table is the chart's detail; the rule's sentence is above the chart in the trade-off part
    const part = must(document.querySelector('[data-trust-part="tradeoff"]'));
    expect(part).toContainElement(fold as HTMLElement);
    expect(part).toHaveTextContent(SLICE_WORDS.share(0.2));
  });
});

describe("A/B", () => {
  it("is absent without the collector's A/B view", () => {
    renderAB(null);
    expect(document.querySelector("[data-ab]")).toBeNull();
  });

  it("prepares, signs under mc-ab-v1 over the prepared summary, then commits", async () => {
    const posts: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ onPost: (route, body) => posts.push([route, body]) }));
    const signed = recorder();
    renderAB();
    const user = userEvent.setup();
    await user.selectOptions(within(panel()).getByLabelText("Items"), "unseen");
    await user.click(within(panel()).getByRole("button", { name: AB_WORDS.start }));
    const dialog = await screen.findByRole("dialog", { name: "Compare version 7 against version 5?" });
    const lead = must(dialog.querySelector("[data-summary-lead]"));
    expect(lead).toHaveTextContent("A/B: version 7 against version 5");
    expect(lead.textContent).not.toMatch(/Target:|Against:|Split:/);
    await user.click(within(dialog).getByRole("button", { name: AB_WORDS.hello }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(panel()).toHaveTextContent("The A/B started.");
    const prepared = preparedABBody();
    expect(posts).toEqual([
      ["ab/prepare", { repo: REPO_CAL, a: VERSION_A, b: VERSION_B, split: "holdout", privacy: "semi" }],
      ["ab/commit", { prepare_id: prepared.prepare_id, nonce: prepared.nonce, signature: "c2ln" }],
    ]);
    expect(signed.map((s) => s[0])).toEqual(["mc-ab-v1"]);
    expect(must(signed[0])[1]).toEqual(
      presenceMessage(prepared.prepare_id, prepared.nonce, await sha256Hex(prepared.summary)),
    );
  });

  it("a prepare answer under another purpose is refused before Hello", async () => {
    server.use(...loopsHandlers({ preparedAB: { ...preparedABBody(), purpose: "mc-golive-v1" } as never }));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const signed = recorder();
    renderAB();
    const user = userEvent.setup();
    await user.click(within(panel()).getByRole("button", { name: AB_WORDS.start }));
    expect(await within(panel()).findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(signed).toEqual([]);
    expect(warn).toHaveBeenCalled();
  });

  it("the same version on both sides cannot be prepared", async () => {
    renderAB();
    const user = userEvent.setup();
    await user.selectOptions(within(panel()).getByLabelText("Version A"), VERSION_B);
    expect(within(panel()).getByRole("button", { name: AB_WORDS.start })).toBeDisabled();
  });

  it("a running A/B shows its looks and spend, and ends early with no Hello", async () => {
    const posts: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ onPost: (route, body) => posts.push([route, body]) }));
    const signed = recorder();
    const running = {
      ab_id: "0123456789abcdef",
      a: VERSION_A,
      b: VERSION_B,
      split: "dev" as const,
      items: 20,
      cost_cap_usd: 2,
      spent_usd: 0.08,
      looks: 1,
      step: "b" as const,
    };
    renderAB(abBody({ running, recorded_running: running.ab_id }));
    expect(within(panel()).getByRole("status")).toHaveTextContent(AB_WORDS.running(running, SLICED.labels));
    expect(within(panel()).queryByRole("button", { name: AB_WORDS.start })).toBeNull();
    const user = userEvent.setup();
    await user.click(within(panel()).getByRole("button", { name: AB_WORDS.endEarly }));
    await waitFor(() => {
      expect(posts).toEqual([["ab/stop", { repo: REPO_CAL }]]);
    });
    expect(signed).toEqual([]);
  });

  it("answers read in the collector's words with their looks, and never the internal split names", () => {
    renderAB();
    const answers = screen.getByRole("list", { name: "A/B answers" });
    expect(answers).toHaveTextContent("Version 7 is within the noise of version 5");
    expect(answers).toHaveTextContent(`(20 ${SLICED.labels.check}, 2 looks, $0.16)`);
    expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
  });
});

/* 5.2 LX (user friction, 2026-11-30): the pickers listed "version 6, 5, 4, 3, 2, 1, 5, 4, 3, 2, 5, 4, 3, 2, 1" with
 * nothing to tell the runs apart. This replays that shape: three runs whose numbers overlap (1-6, 2-5, 1-5), served
 * newest first. Synthetic ids and scores only. */
describe("A/B pickers grouped by run (LX)", () => {
  const DAY = 86_400;
  const NOW_S = 20 * DAY;
  const idOf = (run: number, n: number) =>
    `${String(run).repeat(2)}${String(n).padStart(38, "0")}:${String(run)}${String(n).padStart(63, "0")}`;
  const OUTCOMES = ["rejected", "crashed", "scored", "approved", "live"] as const;
  function threeRuns(): ABView["options"] {
    const out: ABView["options"] = [];
    for (const [run, lo, hi, day] of [
      [3, 1, 5, 16],
      [2, 2, 5, 9],
      [1, 1, 6, 2],
    ] as const) {
      for (let n: number = hi; n >= lo; n -= 1)
        out.push({
          id: idOf(run, n),
          number: n,
          state: "rejected",
          run,
          run_started: day * DAY,
          check: n === 1 && run === 1 ? null : 0.5 + n / 100 + run / 1000,
          outcome: OUTCOMES[(n + run) % OUTCOMES.length],
        });
    }
    return out;
  }
  const options = (select: HTMLElement) => [...select.querySelectorAll("option")];
  function renderABWith(opts: ABView["options"]) {
    const { now } = FIXTURES.slices;
    const body = (o: ABView["options"]) => (
      <LoopBody
        detail={{ ...SLICED, ab: abBody({ options: o }), promotion: promotionBody() }}
        privacy="semi"
        now={now}
      />
    );
    const harness = renderWithData(body(opts));
    return {
      rerenderBody: (o: ABView["options"]) => {
        harness.rerender(
          <DataProvider stream={harness.stream} queryClient={harness.queryClient}>
            {body(o)}
          </DataProvider>,
        );
      },
    };
  }
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("the option words: version, best check score and outcome; the run when there are several", () => {
    const o = must(threeRuns()[0]);
    expect(abOptionText(o, false)).toBe("version 5 · 0.553 check · approved");
    // nit 11: "rejected" always says by whom
    expect(abOptionText({ ...o, outcome: "rejected" }, false)).toBe(
      "version 5 · 0.553 check · rejected by the rules",
    );
    expect(abOptionText(o, true)).toBe("version 5 · 0.553 check · approved · run 3");
    expect(abOptionText({ ...o, check: null, outcome: "live" }, false)).toBe("version 5 · not scored · live");
    expect(abOptionText({ id: o.id, number: 5, state: "active" }, true)).toBe("version 5"); // before LX: as before
    expect(abOptionText({ ...o, check: null, outcome: "scored" }, false)).toBe("version 5 · not scored");
    expect(abOptionText({ ...o, run: null }, true)).toBe(
      "version 5 · 0.553 check · approved · run not recorded",
    );
  });

  it("one recorded run beside versions with no run: both are named, so no two options read the same", () => {
    const [x] = threeRuns();
    const twin = { ...must(x), id: idOf(9, 5), run: null };
    renderAB(abBody({ options: [must(x), twin] }));
    const texts = options(within(panel()).getByLabelText("Version A")).map((o) => o.textContent);
    expect(texts).toEqual([
      "version 5 · 0.553 check · approved · run 3",
      "version 5 · 0.553 check · approved · run not recorded",
    ]);
  });

  it("a picked version that a poll no longer offers falls back to the default pair", async () => {
    const all = threeRuns();
    const { rerenderBody } = renderABWith(all);
    const user = userEvent.setup();
    await user.selectOptions(within(panel()).getByLabelText("Version A"), idOf(1, 6));
    expect(within(panel()).getByLabelText("Version A")).toHaveValue(idOf(1, 6));
    rerenderBody(all.filter((o) => o.id !== idOf(1, 6)));
    expect(within(panel()).getByLabelText("Version A")).toHaveValue(idOf(3, 4));
  });

  it("groups by run, the newest run first and the newest version first in each, labelled with the run's age", () => {
    const shuffled = [...threeRuns()].reverse();
    const groups = abGroups(shuffled, NOW_S);
    expect(groups.map((g) => g.label)).toEqual(["Run 3 · 4 d ago", "Run 2 · 11 d ago", "Run 1 · 18 d ago"]);
    expect(groups.map((g) => g.options.map((o) => o.number))).toEqual([
      [5, 4, 3, 2, 1],
      [5, 4, 3, 2],
      [6, 5, 4, 3, 2, 1],
    ]);
    expect(abRunLabel(3, null, NOW_S)).toBe("Run 3");
    expect(abDefaultPair(groups)).toEqual({ a: idOf(3, 4), b: idOf(3, 5) });
  });

  it("versions whose run is not recorded come last; options from before LX stay one list in the served order", () => {
    const [x, y] = threeRuns();
    const groups = abGroups([{ ...must(x), run: null }, must(y)], NOW_S);
    expect(groups.map((g) => g.label)).toEqual(["Run 3 · 4 d ago", "Run not recorded"]);
    const old = abBody().options;
    expect(abGroups(old, NOW_S)).toEqual([{ run: null, label: "", options: old }]);
  });

  it("the default pair falls back to the two newest overall when the newest run has one version", () => {
    const all = threeRuns().filter((o) => o.run !== 3 || o.number === 5);
    expect(abDefaultPair(abGroups(all, NOW_S))).toEqual({ a: idOf(2, 5), b: idOf(3, 5) });
  });

  it("on the page: three optgroups, no two options read the same, and the default pair is the newest run's two newest", () => {
    vi.spyOn(Date, "now").mockReturnValue(NOW_S * 1000);
    renderAB(abBody({ options: threeRuns() }));
    for (const label of ["Version A", "Version B"]) {
      const select = within(panel()).getByLabelText(label);
      const groups = [...select.querySelectorAll("optgroup")];
      expect(groups.map((g) => g.label)).toEqual(["Run 3 · 4 d ago", "Run 2 · 11 d ago", "Run 1 · 18 d ago"]);
      const texts = options(select).map((o) => o.textContent);
      expect(texts).toHaveLength(15);
      expect(new Set(texts).size).toBe(15);
      expect(texts[0]).toBe("version 5 · 0.553 check · approved · run 3");
    }
    expect(within(panel()).getByLabelText("Version A")).toHaveValue(idOf(3, 4));
    expect(within(panel()).getByLabelText("Version B")).toHaveValue(idOf(3, 5));
    expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
  });

  it("the confirm names the runs when the two versions come from different runs, and not when they share one", async () => {
    server.use(...loopsHandlers({}));
    recorder();
    renderAB(abBody({ options: threeRuns() }));
    const user = userEvent.setup();
    await user.click(within(panel()).getByRole("button", { name: AB_WORDS.start }));
    expect(
      await screen.findByRole("dialog", { name: "Compare version 5 against version 4?" }),
    ).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    await user.selectOptions(within(panel()).getByLabelText("Version A"), idOf(1, 5));
    await user.click(within(panel()).getByRole("button", { name: AB_WORDS.start }));
    expect(
      await screen.findByRole("dialog", { name: "Compare version 5 (run 3) against version 5 (run 1)?" }),
    ).toBeInTheDocument();
  });

  it("a collector from before LX still draws one flat list with the old words", () => {
    renderAB();
    const select = within(panel()).getByLabelText("Version A");
    expect(select.querySelectorAll("optgroup")).toHaveLength(0);
    expect(options(select).map((o) => o.textContent)).toEqual(["version 7", "version 5"]);
  });
});
