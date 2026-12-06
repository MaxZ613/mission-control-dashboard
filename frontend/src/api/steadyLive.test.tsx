/**
 * 5.2 WU (docs/briefs/s5-2-wu-warmup-flicker.md): Running now holds steady while the server warms up.
 *
 * The friction: after a collector restart (and 5.2 CR's sidecar restart on new code), Running now "kept changing for a
 * while". The probe (report) found the page drew every half-read "late" board the new backend served: old runs shown as
 * working one after another, an empty board between two, pills that changed when the read reached them. These tests
 * replay that shape (field names, order, the restart and rebase; never real content): the rule in steadyLive.ts first,
 * on small tidy cases, then the page on a realistic warm-up recorded frame by frame.
 * 5.2 RW moved the hold into the data hook (every reader gets it): the held board is now the full board's rows marked
 * partial (one wording, "still loading", from the data), and the hold is shared per query client.
 */
import { act, screen, waitFor, within } from "@testing-library/react";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { WARMUP_LATE_TEXT, WARMUP_LOADING_TEXT, type AgentRun, type AgentsLive } from "@/api/agents";
import { apiBase } from "@/api/base";
import { codeRestarter } from "@/api/rebase";
import type { Source } from "@/api/useSource";
import { useSettings } from "@/settings";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import {
  AGENTS_BASE,
  agentsHandlers,
  attentionBody,
  healthBody,
  liveBody,
  run,
  signedJson,
  usageBody,
} from "@/test/agents";
import { server } from "@/test/server";
import { AgentsPage } from "@/agents/AgentsPage";
import {
  EMPTY_STEADY,
  FIRST_HOLD_MS,
  HOLD_MAX_MS,
  STILL_LOADING_TEXT,
  steadyLive,
  type SteadyState,
} from "./steadyLive";

const NEW = "http://127.0.0.1:50999"; // the restarted sidecar's base
vi.mock("@/api/backend", async (original) => ({
  ...(await original<typeof import("@/api/backend")>()),
  restartBackend: vi.fn(() => Promise.resolve("http://127.0.0.1:50999")),
}));

const id = (n: number) => `0a1b2c3d-0000-4000-8000-${n.toString(16).padStart(12, "0")}`;
const row = (n: number, pill: AgentRun["pill"] = "working", children: AgentRun[] = []) =>
  run({
    run_id: id(n),
    project: `Proj${String(n)}`,
    pill,
    status: pill === "waiting" ? "waiting_approval" : pill,
    children,
  });
const late = (runs: AgentRun[]): AgentsLive => ({ ...liveBody(runs), warmup: "late", partial: true });
const loading = (): AgentsLive => ({ ...liveBody([]), warmup: "loading", partial: true });

/* --- the rule, on tidy cases -------------------------------------------------------------------------------------- */

function src(data: AgentsLive | null, receivedAt: number | null, over: Partial<Source<AgentsLive>> = {}) {
  const source: Source<AgentsLive> =
    data === null
      ? {
          status: "loading",
          data: null,
          stale: false,
          error: null,
          fetchedAt: null,
          receivedAt: null,
          version: null,
        }
      : {
          status: "ok",
          data,
          stale: false,
          error: null,
          fetchedAt: data.generated_at,
          receivedAt,
          version: null,
        };
  return { ...source, ...over };
}
function fold(sources: Source<AgentsLive>[], privacy = "off", start: SteadyState<AgentsLive> = EMPTY_STEADY) {
  let state = start;
  return sources.map((s) => {
    const out = steadyLive(state, s, privacy);
    state = out.state;
    return { ...out.view, state };
  });
}

/** The view draws `full`'s board, held (its rows, marked partial). */
function heldOf(view: Source<AgentsLive> | undefined, full: Source<AgentsLive>): boolean {
  return view?.data?.groups === full.data?.groups && view?.data?.partial === true;
}

describe("steadyLive: the rule", () => {
  const full = src(liveBody([row(1), row(2, "waiting")]), 1_000);

  it("a full answer is drawn as it is and remembered", () => {
    const [step] = fold([full]);
    expect(step?.source).toBe(full);
    expect(step?.holding).toBe(false);
    expect(step?.state.full).toBe(full);
  });

  it("partial answers after a full one: the full board's rows stay drawn, marked partial, the same object each time", () => {
    const steps = fold([full, src(late([row(9)]), 2_000), src(late([]), 3_000)]);
    for (const step of steps.slice(1)) {
      expect(step.source.data?.groups).toBe(full.data?.groups); // its rows, as they were
      expect(step.source.data?.partial).toBe(true); // RW: so every header says "still loading"
      expect(step.source.data?.warmup).toBe("ready");
      expect(step.source.receivedAt).toBe(full.receivedAt);
      expect(step.holding).toBe(true);
    }
    expect(steps[2]?.source).toBe(steps[1]?.source); // (one object: no re-render per half-read answer)
    expect(full.data?.partial).toBe(false); // the remembered answer itself is untouched
  });

  it("the next full answer replaces it, even one that drops a row", () => {
    const next = src(liveBody([row(2, "idle")]), 4_000);
    const steps = fold([full, src(late([row(9)]), 2_000), next]);
    expect(steps[2]?.source).toBe(next);
    expect(steps[2]?.holding).toBe(false);
    expect(steps[2]?.state.since).toBeNull();
  });

  it("a first load with only partial answers is Loading (the warm-up's quiet line), never a half-read row", () => {
    const steps = fold([src(late([row(9)]), 1_000), src(late([row(9), row(8)]), 5_000)]);
    for (const step of steps) {
      expect(step.source.status).toBe("loading");
      expect(step.source.data).toBeNull();
      expect(step.source.warmup).toBe("loading");
      expect(step.holding).toBe(true);
    }
  });

  it("a full board is held for HOLD_MAX_MS of partial answers, then the partial answer is drawn as served", () => {
    const first = src(late([row(9)]), 10_000);
    const before = src(late([row(8)]), 10_000 + HOLD_MAX_MS - 1);
    const at = src(late([row(7)]), 10_000 + HOLD_MAX_MS);
    const steps = fold([full, first, before, at]);
    expect(heldOf(steps[2]?.source, full)).toBe(true);
    expect(steps[3]?.source).toBe(at);
    expect(steps[3]?.holding).toBe(false);
  });

  it("a first load shows Loading for FIRST_HOLD_MS of partial answers, then the partial answer as served", () => {
    const first = src(late([row(9)]), 0);
    const before = src(late([row(8)]), FIRST_HOLD_MS - 1);
    const at = src(late([row(7)]), FIRST_HOLD_MS);
    const steps = fold([first, before, at]);
    expect(steps[1]?.source.status).toBe("loading");
    expect(steps[2]?.source).toBe(at);
  });

  it("the hold is timed from the first partial answer after the last full one, not from the first ever", () => {
    const again = src(liveBody([row(3)]), HOLD_MAX_MS * 2);
    const partial = src(late([row(9)]), HOLD_MAX_MS * 2 + 1_000);
    const steps = fold([full, src(late([row(9)]), 2_000), again, partial]);
    // (and FIRST_HOLD_MS is the same bound: a first load waits as long as a held board)
    expect(FIRST_HOLD_MS).toBe(HOLD_MAX_MS);
    expect(heldOf(steps[3]?.source, again)).toBe(true);
    expect(steps[3]?.holding).toBe(true);
  });

  it("a privacy change never shows the previous level's board: it starts over", () => {
    const [first] = fold([full], "off");
    const out = steadyLive(first?.state ?? EMPTY_STEADY, src(late([row(9)]), 2_000), "semi");
    expect(out.view.source.data).toBeNull();
    expect(out.state.full).toBeNull();
    expect(out.state.privacy).toBe("semi");
  });

  it("a failed refresh while holding marks the held board stale with its reason; a fresh attempt does not", () => {
    const failed = src(late([row(9)]), 2_000, { stale: true, error: "unreachable" });
    const steps = fold([full, failed]);
    expect(heldOf(steps[1]?.source, full)).toBe(true);
    expect(steps[1]?.source.stale).toBe(true);
    expect(steps[1]?.source.error).toBe("unreachable");
    const held = src(liveBody([row(1)]), 1_000, { stale: true }); // held across a re-warm (useSource's R-M-2)
    const view = fold([held, src(late([]), 2_000)])[1]?.source;
    expect(heldOf(view, held)).toBe(true);
    expect(view?.stale).toBe(true); // (still stale: the widget's header then says it once, see sayOnce)
    expect(view?.error).toBeNull();
  });

  it("no answer yet, or an unavailable one: drawn as it is, the state kept", () => {
    const [first] = fold([full]);
    const state = first?.state ?? EMPTY_STEADY;
    const unavailable = src(null, null, { status: "unavailable", error: "timeout" });
    const out = steadyLive(state, unavailable, "off");
    expect(out.view.source).toBe(unavailable);
    expect(out.state).toBe(state);
  });

  it("a ready server's partial answer is drawn as served; the last full board stays remembered for a warm-up", () => {
    const busy = src({ ...liveBody([row(1), row(5)]), partial: true }, 2_000);
    const steps = fold([full, src(late([row(9)]), 2_000), busy, src(late([row(8)]), 3_000 + HOLD_MAX_MS)]);
    expect(steps[2]?.source).toBe(busy);
    expect(steps[2]?.holding).toBe(false);
    expect(steps[2]?.state.since).toBeNull(); // the hold's clock starts again at the next half-read answer
    expect(heldOf(steps[3]?.source, full)).toBe(true);
    expect(fold([busy])[0]?.source).toBe(busy); // a first load too: a ready server's rows are drawn
  });

  it("an answer with no arrival time never moves the hold", () => {
    const steps = fold([full, src(late([row(9)]), null), src(late([row(8)]), HOLD_MAX_MS * 3)]);
    expect(heldOf(steps[1]?.source, full)).toBe(true);
    expect(heldOf(steps[2]?.source, full)).toBe(true); // the hold was timed from this answer, not from 0
  });

  it("is idempotent: the same inputs again return the same state object (no render loop)", () => {
    const partial = src(late([row(9)]), 2_000);
    const [, second] = fold([full, partial]);
    const state = second?.state ?? EMPTY_STEADY;
    expect(steadyLive(state, partial, "off").state).toBe(state);
    const [only] = fold([full]);
    expect(steadyLive(only?.state ?? EMPTY_STEADY, full, "off").state).toBe(only?.state);
  });
});

/* --- the page, on a realistic warm-up, frame by frame ---------------------------------------------------------- */

// The board before the restart: a parent with a subagent, one waiting for approval, one idle (shape only)
const BEFORE = () => liveBody([row(1, "working", [row(101)]), row(2, "waiting"), row(3, "idle")]);
let live: AgentsLive = BEFORE();
let code: "current" | "stale" = "current";

beforeEach(() => {
  resetStores();
  mockApi();
  useSettings.setState({ privacy: "off" });
  live = BEFORE();
  code = "current";
  server.use(
    http.get("*/api/agents/live", ({ request }) => signedJson(request, live)),
    http.get("*/api/agents/attention", ({ request }) =>
      signedJson(request, attentionBody([], { warmup: live.warmup, partial: live.partial })),
    ),
    http.get("*/api/agents/usage", ({ request }) => signedJson(request, usageBody())),
    http.get("*/api/agents/health", ({ request }) =>
      signedJson(request, {
        ...healthBody(),
        server_code: new URL(request.url).origin === NEW ? "current" : code,
      }),
    ),
    ...agentsHandlers({}),
    // the moved app's other routes on the new sidecar (launches, loops, projects, ...): answered as the old one did
    http.all(`${NEW}/*`, ({ request }) => fetch(new Request(request.url.replace(NEW, AGENTS_BASE), request))),
  );
});
afterEach(() => {
  codeRestarter.reset();
});

/** Records every distinct state of the Running now card (its rows in order, the header mark, Loading, the late note). */
function recorder(board: HTMLElement) {
  const frames: { rows: string[]; mark: boolean; loading: boolean; lateNote: boolean; label: string }[] = [];
  let label = "start";
  const snap = () => {
    const rows = [...board.querySelectorAll("[data-run-item]")].map(
      (el) => el.getAttribute("data-run-item") ?? "",
    );
    const text = board.textContent;
    const frame = {
      rows,
      mark: text.includes(STILL_LOADING_TEXT),
      loading: text.includes(WARMUP_LOADING_TEXT),
      lateNote: text.includes(WARMUP_LATE_TEXT),
      label,
    };
    const last = frames[frames.length - 1];
    if (
      last === undefined ||
      JSON.stringify({ ...last, label: "" }) !== JSON.stringify({ ...frame, label: "" })
    )
      frames.push(frame);
  };
  const observer = new MutationObserver(snap);
  observer.observe(board, { subtree: true, childList: true, characterData: true, attributes: true });
  onTestFinished(() => {
    observer.disconnect();
  });
  return {
    frames,
    snap,
    label: (next: string) => {
      label = next;
    },
  };
}

/** Rows that left the drawn board and later came back (the "spasm"), across the recorded frames. */
function cameBack(frames: { rows: string[] }[]): string[] {
  const gone = new Set<string>();
  const back: string[] = [];
  let prev: string[] = [];
  for (const { rows } of frames) {
    for (const r of rows) if (gone.has(r)) back.push(r);
    for (const r of prev) if (!rows.includes(r)) gone.add(r);
    for (const r of rows) gone.delete(r);
    prev = rows;
  }
  return back;
}

type Harness = ReturnType<typeof renderApp>;
async function answer(harness: Harness, next: AgentsLive, rec: ReturnType<typeof recorder>, label: string) {
  live = next;
  rec.label(label);
  await act(async () => {
    await harness.data.queryClient.refetchQueries({ queryKey: ["agents-live"] });
    await new Promise((resolve) => setTimeout(resolve, 20)); // let the page draw it
  });
  rec.snap();
}

const runningNow = () => screen.getByRole("region", { name: "Running now" });
const ids = (...ns: number[]) => ns.map(id);

describe("the Agents page through a warm-up (5.2 WU friction replay)", () => {
  it("three partial answers that grow and reorder, then full: no row vanishes and comes back; marked while partial", async () => {
    const harness = renderApp(<AgentsPage />);
    const board = runningNow();
    const rec = recorder(board);
    await waitFor(() => {
      expect(board.querySelectorAll("[data-run-item]")).toHaveLength(4);
    });
    rec.snap();
    // the half-read boards, as the probe recorded them: a phantom old run, another, then two real rows out of order
    await answer(harness, late([row(11)]), rec, "late 1");
    await answer(harness, late([row(11), row(12)]), rec, "late 2");
    await answer(harness, late([row(3, "working"), row(1)]), rec, "late 3");
    const during = rec.frames.filter((f) => f.label.startsWith("late"));
    expect(during.length).toBeGreaterThan(0);
    for (const f of during) {
      expect(f.rows).toEqual(ids(1, 101, 2, 3)); // the last full board, as it was
      expect(f.mark).toBe(true);
      expect(f.lateNote).toBe(false); // the rows are a full board's: the half-read note would be wrong
    }
    expect(within(board).getByText(`4 live · ${STILL_LOADING_TEXT}`)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Running now 4" })).toBeInTheDocument(); // the count holds too
    // full: the run that ended meanwhile (3) goes, a new one (4) comes; the mark clears
    await answer(harness, liveBody([row(1, "working", [row(101)]), row(2, "waiting"), row(4)]), rec, "full");
    const last = rec.frames[rec.frames.length - 1];
    expect(last?.rows).toEqual(ids(1, 101, 2, 4));
    expect(last?.mark).toBe(false);
    expect(within(board).getByText("4 live")).toBeInTheDocument();
    expect(cameBack(rec.frames)).toEqual([]);
    expect(rec.frames.some((f) => f.rows.length === 0)).toBe(false); // never an empty board
  });

  it("a ready server's partial answer (a busy refresh) is drawn as served, marked: the board never freezes", async () => {
    const harness = renderApp(<AgentsPage />);
    const board = runningNow();
    const rec = recorder(board);
    await waitFor(() => {
      expect(board.querySelectorAll("[data-run-item]")).toHaveLength(4);
    });
    await answer(harness, { ...liveBody([row(1), row(2, "waiting"), row(5)]), partial: true }, rec, "busy");
    expect(rec.frames[rec.frames.length - 1]?.rows).toEqual(ids(1, 2, 5));
    expect(within(board).getByText(`3 live · ${STILL_LOADING_TEXT}`)).toBeInTheDocument();
    await answer(harness, liveBody([row(1), row(2, "waiting"), row(5)]), rec, "full");
    expect(within(board).getByText("3 live")).toBeInTheDocument();
  });

  it("past the cap, a half-read board is drawn with the server's note once, and no header mark", async () => {
    const realNow = Date.now.bind(Date);
    let offset = 0;
    const clock = vi.spyOn(Date, "now").mockImplementation(() => realNow() + offset);
    onTestFinished(() => {
      clock.mockRestore();
    });
    const harness = renderApp(<AgentsPage />);
    const board = runningNow();
    const rec = recorder(board);
    await waitFor(() => {
      expect(board.querySelectorAll("[data-run-item]")).toHaveLength(4);
    });
    await answer(harness, late([row(11)]), rec, "late");
    expect(rec.frames[rec.frames.length - 1]?.rows).toEqual(ids(1, 101, 2, 3));
    offset = HOLD_MAX_MS;
    await answer(harness, late([row(12)]), rec, "late past the cap");
    expect(rec.frames[rec.frames.length - 1]?.rows).toEqual(ids(12));
    expect(within(board).getAllByText(WARMUP_LATE_TEXT)).toHaveLength(1);
    expect(within(board).queryByText(new RegExp(STILL_LOADING_TEXT))).not.toBeInTheDocument();
    expect(within(board).getByText("1 live")).toBeInTheDocument();
  });

  it("a first load with no full board yet: Loading, with no rows and no count, until the first full answer", async () => {
    live = loading();
    const harness = renderApp(<AgentsPage />);
    const board = runningNow();
    const rec = recorder(board);
    await answer(harness, late([row(11)]), rec, "late 1");
    await answer(harness, late([row(11), row(12)]), rec, "late 2");
    await answer(harness, late([row(12), row(1)]), rec, "late 3");
    for (const f of rec.frames) {
      expect(f.rows).toEqual([]);
      expect(f.loading).toBe(true);
    }
    expect(board).toHaveAttribute("aria-busy", "true");
    expect(screen.getByRole("button", { name: "Running now" })).toBeInTheDocument(); // no number yet
    await answer(harness, BEFORE(), rec, "full");
    expect(rec.frames[rec.frames.length - 1]?.rows).toEqual(ids(1, 101, 2, 3));
    expect(within(board).queryByText(WARMUP_LOADING_TEXT)).not.toBeInTheDocument();
    expect(cameBack(rec.frames)).toEqual([]);
  });

  it("a privacy change during the warm-up never shows the board held at the old level", async () => {
    const harness = renderApp(<AgentsPage />);
    const board = runningNow();
    await waitFor(() => {
      expect(board.querySelectorAll("[data-run-item]")).toHaveLength(4);
    });
    live = late([row(11)]);
    await act(async () => {
      await harness.data.queryClient.refetchQueries({ queryKey: ["agents-live"] });
    });
    expect(board.querySelectorAll("[data-run-item]")).toHaveLength(4); // held at "off"
    act(() => {
      useSettings.setState({ privacy: "semi" });
    });
    await waitFor(() => {
      expect(harness.data.queryClient.getQueryState(["agents-live", "semi"])?.status).toBe("success");
    });
    expect(board.querySelectorAll("[data-run-item]")).toHaveLength(0); // a first load at "semi": Loading
    expect(within(board).getByText(WARMUP_LOADING_TEXT)).toBeInTheDocument();
  });

  it("the Older card and the jump row hold with the board (one answer for the page)", async () => {
    window.localStorage.setItem("mc.agents.cards.v1", JSON.stringify({ older: true }));
    live = liveBody(
      [row(1)],
      {},
      [row(40, "idle"), row(41, "idle")].map((r) => ({ ...r, stale: true })),
    );
    const harness = renderApp(<AgentsPage />);
    const rec = recorder(runningNow());
    const older = await screen.findByRole("region", { name: "Older" });
    await waitFor(() => {
      expect(within(older).getAllByText(/Proj4[01]/).length).toBeGreaterThan(0);
    });
    await answer(harness, late([row(11)]), rec, "late");
    expect(within(older).getAllByText(/Proj4[01]/).length).toBeGreaterThan(0);
    expect(within(older).queryByText("No older runs.")).not.toBeInTheDocument();
    const jump = screen.getByRole("navigation", { name: "Agents page sections" });
    expect(within(jump).getByRole("link", { name: "Older 2" })).toBeInTheDocument();
    expect(within(jump).getByRole("link", { name: "Running 1" })).toBeInTheDocument();
  });

  it("the sidecar restart (5.2 CR) and its rebase, then the new backend's warm-up: never an empty frame", async () => {
    const harness = renderApp(<AgentsPage />);
    const board = runningNow();
    const rec = recorder(board);
    await waitFor(() => {
      expect(board.querySelectorAll("[data-run-item]")).toHaveLength(4);
    });
    rec.snap();
    // the collector came back on newer code: the health answer says stale, the app restarts its sidecar and moves to it
    rec.label("restart");
    await waitFor(() => {
      expect(harness.data.queryClient.getQueryState(["agents-health", "off"])?.fetchStatus).toBe("idle");
    });
    code = "stale";
    live = loading(); // the new sidecar reads its store from the start
    await act(async () => {
      await harness.data.queryClient.refetchQueries({ queryKey: ["agents-health"] });
    });
    await waitFor(() => {
      expect(apiBase()).toBe(NEW);
    });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 30));
    });
    rec.snap();
    await answer(harness, loading(), rec, "new sidecar loading");
    await answer(harness, late([row(11)]), rec, "late 1");
    await answer(harness, late([]), rec, "late 2 (empty)");
    await answer(harness, late([row(1), row(13)]), rec, "late 3");
    await answer(harness, liveBody([row(1, "working", [row(101)]), row(2, "waiting"), row(4)]), rec, "full");
    expect(rec.frames.some((f) => f.rows.length === 0)).toBe(false);
    expect(cameBack(rec.frames)).toEqual([]);
    for (const f of rec.frames.filter((x) => x.label !== "full")) expect(f.rows).toEqual(ids(1, 101, 2, 3));
    expect(rec.frames[rec.frames.length - 1]?.rows).toEqual(ids(1, 101, 2, 4));
  });
});
