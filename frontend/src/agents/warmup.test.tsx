import { act, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  WARMUP_LATE_TEXT,
  WARMUP_LOADING_TEXT,
  type AgentsAttention,
  type AgentsLive,
  type AgentsUsage,
} from "@/api/agents";
import { useSettings } from "@/settings";
import { Shell } from "@/shell/Shell";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import { agentsHandlers, attentionBody, attentionItem, liveBody, run, total, usageBody } from "@/test/agents";
import { server } from "@/test/server";
import { Panel } from "@/widgets/Panel";
import { getWidget } from "@/widgets/registry";
import { ALL_CLEAR_TEXT } from "@/widgets/agents-attention/AgentsAttention";
import { AgentsPage } from "./AgentsPage";
import { FIRST_HOLD_MS } from "@/api/steadyLive";

/*
 * wi-m: while the server's view has not read its store to the head (after a restart, or a reset), the live, attention and
 * usage answers say `warmup: "loading"`. The data layer shows such an answer as loading, so every place that reads it
 * (the Agents page, each agents widget, the sidebar badge) shows a quiet "Loading agents…" and none of its content: no
 * rows, no "Needs you" pill, no zero count that later jumps. The answers here even carry rows, to show that the client
 * never renders what a loading answer holds. After the server's time cap the answers say "late": rows with a note.
 */

const VEGA = "0a1b2c3d-0000-4000-8000-0000000000a1";
const ORION = "0a1b2c3d-0000-4000-8000-0000000000a2";
const waiting = run({ run_id: VEGA, project: "Vega", status: "waiting_approval", pill: "waiting" });
const working = run({ run_id: ORION, project: "Orion" });
const item = attentionItem({ run_id: VEGA, group_key: VEGA, project: "Vega" });
type Warm = AgentsLive["warmup"];

const live = (warmup: Warm): AgentsLive =>
  liveBody([waiting, working], { warmup, partial: warmup !== "ready" });
// (late: the server serves nothing that needs the user, second review R-M-1; loading carries the item to show the client
// never renders it)
const attention = (warmup: Warm): AgentsAttention =>
  attentionBody(warmup === "late" ? [] : [item], {
    warmup,
    partial: warmup !== "ready",
    ...(warmup === "ready" ? {} : { alerts: [] }),
    ...(warmup === "late" ? { count: 0 } : {}),
  });
const usage = (warmup: Warm): AgentsUsage => ({
  ...usageBody({ "claude-code": [total(12_345), total(54_321), total(2_000)] }),
  warmup,
  partial: warmup !== "ready",
});

const answers: { live: AgentsLive; attention: AgentsAttention; usage: AgentsUsage } = {
  live: live("loading"),
  attention: attention("loading"),
  usage: usage("loading"),
};
function serve(warmup: Warm) {
  answers.live = live(warmup);
  answers.attention = attention(warmup);
  answers.usage = usage(warmup);
}

beforeEach(() => {
  resetStores();
  mockApi();
  useSettings.setState({ privacy: "off" });
  serve("loading");
  server.use(...agentsHandlers(answers));
});

type Harness = ReturnType<typeof renderApp>;
async function refetch(harness: Harness, warmup: Warm) {
  serve(warmup);
  await act(async () => {
    await harness.data.queryClient.invalidateQueries();
  });
}

/** 5.2 RW: a clock the test can move (the warm-up hold measures its first-load cap with Date.now). */
function movableClock(): { pass: (ms: number) => void } {
  const realNow = Date.now.bind(Date);
  let offset = 0;
  const clock = vi.spyOn(Date, "now").mockImplementation(() => realNow() + offset);
  onTestFinished(() => {
    clock.mockRestore();
  });
  return {
    pass: (ms) => {
      offset += ms;
    },
  };
}

/** Every agents answer has arrived (and was shown as loading): the fetches are done, not merely not started. */
async function answered(harness: Harness, keys: readonly string[] = ["agents-live", "agents-attention"]) {
  await waitFor(() => {
    for (const key of keys)
      expect(harness.data.queryClient.getQueryState([key, "off"])?.status).toBe("success");
  });
}

describe("the Agents page while the server warms up", () => {
  it("shows Loading agents… in each section, with no rows, no Needs you pill and no counts; then the rows", async () => {
    const harness = renderApp(<AgentsPage />);
    await answered(harness);
    const needs = screen.getByRole("region", { name: "Needs you" });
    const board = screen.getByRole("region", { name: "Running now" });
    for (const region of [needs, board]) {
      expect(within(region).getByText(WARMUP_LOADING_TEXT)).toBeInTheDocument();
      expect(region).toHaveAttribute("aria-busy", "true");
    }
    expect(screen.queryByText("Vega")).not.toBeInTheDocument();
    expect(screen.queryByText("Orion")).not.toBeInTheDocument();
    expect(screen.queryByRole("tree")).not.toBeInTheDocument();
    expect(screen.queryByText(/needs? you/i, { selector: "span" })).not.toBeInTheDocument();
    // the cards and the jump row carry no count yet (a 0 that later jumps)
    expect(screen.getByRole("button", { name: "Needs you" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Running now" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Older" })).toBeInTheDocument();
    const jump = screen.getByRole("navigation", { name: "Agents page sections" });
    expect(within(jump).queryByText(/\d/)).not.toBeInTheDocument();

    await refetch(harness, "ready");
    expect(await within(board).findByRole("tree", { name: "Live agents" })).toBeInTheDocument();
    expect(screen.queryByText(WARMUP_LOADING_TEXT)).not.toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Needs you 1" })).toBeInTheDocument();
    expect(within(needs).getAllByText("Vega").length).toBeGreaterThan(0);
  });

  it("a server that resets after being ready (a prune) keeps the page as it was: no skeletons, no jump, rows held", async () => {
    serve("ready");
    const harness = renderApp(<AgentsPage />);
    const board = screen.getByRole("region", { name: "Running now" });
    expect(await within(board).findByRole("tree", { name: "Live agents" })).toBeInTheDocument();
    await refetch(harness, "loading");
    await waitFor(() => {
      expect(harness.data.queryClient.getQueryState(["agents-live", "off"])?.fetchStatus).toBe("idle");
    });
    expect(within(board).getByRole("tree", { name: "Live agents" })).toBeInTheDocument();
    expect(screen.queryByText(WARMUP_LOADING_TEXT)).not.toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Needs you 1" })).toBeInTheDocument();
  });

  it("second review R-M-2: the answer held across a re-warm is shown stale (the Stale pill), not as fresh", async () => {
    serve("ready");
    const harness = renderApp(<AgentsPage />);
    const board = screen.getByRole("region", { name: "Running now" });
    expect(await within(board).findByRole("tree", { name: "Live agents" })).toBeInTheDocument();
    expect(within(board).queryByRole("button", { name: /^Stale/ })).not.toBeInTheDocument();
    await refetch(harness, "loading");
    expect(await within(board).findByRole("button", { name: /^Stale/ })).toBeInTheDocument();
    expect(within(board).getByRole("tree", { name: "Live agents" })).toBeInTheDocument();
    await refetch(harness, "ready");
    await waitFor(() => {
      expect(within(board).queryByRole("button", { name: /^Stale/ })).not.toBeInTheDocument();
    });
  });

  it("second review R-M-1: late shows no Needs you count, no All clear and no badge; the note says why", async () => {
    // 5.2 RW: the attention answer is held like the live board, so a first load over "late" is Loading (no count, no
    // All clear) until FIRST_HOLD_MS; past it, the late note
    const clock = movableClock();
    serve("late");
    const harness = renderApp(<Shell />);
    const nav = screen.getByRole("navigation", { name: "Main" });
    act(() => {
      within(nav)
        .getByRole("button", { name: /^Agents/ })
        .click();
    });
    const needs = await screen.findByRole("region", { name: "Needs you" });
    await answered(harness);
    expect(within(needs).getByText(WARMUP_LOADING_TEXT)).toBeInTheDocument();
    expect(within(needs).queryByText(ALL_CLEAR_TEXT)).not.toBeInTheDocument();
    expect(within(nav).queryByTestId("agents-badge")).not.toBeInTheDocument();
    clock.pass(FIRST_HOLD_MS);
    await refetch(harness, "late");
    expect(await within(needs).findByText(WARMUP_LATE_TEXT)).toBeInTheDocument();
    expect(within(needs).queryByText(ALL_CLEAR_TEXT)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Needs you" })).toBeInTheDocument(); // no count, not "Needs you 0"
    expect(within(nav).queryByTestId("agents-badge")).not.toBeInTheDocument();
    await refetch(harness, "ready");
    expect(await screen.findByRole("button", { name: "Needs you 1" })).toBeInTheDocument();
    expect(within(nav).getByTestId("agents-badge")).toHaveTextContent("1");
  });

  it("the Older card, opened, says Loading agents… rather than No older runs", async () => {
    window.localStorage.setItem("mc.agents.cards.v1", JSON.stringify({ older: true }));
    const harness = renderApp(<AgentsPage />);
    await answered(harness);
    const older = await screen.findByRole("region", { name: "Older" });
    expect(within(older).getByText(WARMUP_LOADING_TEXT)).toBeInTheDocument();
    expect(within(older).queryByText("No older runs.")).not.toBeInTheDocument();
  });

  it("after the time cap (late): the rows with the still-catching-up note, once per section", async () => {
    // 5.2 WU: a first load with no full board shows Running now as Loading over late answers for FIRST_HOLD_MS (no
    // half-read rows); past it, the late rows are drawn with the note (the server's cap, then the page's)
    const realNow = Date.now.bind(Date);
    let offset = 0;
    const clock = vi.spyOn(Date, "now").mockImplementation(() => realNow() + offset);
    onTestFinished(() => {
      clock.mockRestore();
    });
    const harness = renderApp(<AgentsPage />);
    await refetch(harness, "late");
    const board = screen.getByRole("region", { name: "Running now" });
    await waitFor(() => {
      expect(harness.data.queryClient.getQueryState(["agents-live", "off"])?.status).toBe("success");
    });
    expect(within(board).getByText(WARMUP_LOADING_TEXT)).toBeInTheDocument();
    expect(within(board).queryByRole("tree")).not.toBeInTheDocument();
    offset = FIRST_HOLD_MS;
    await refetch(harness, "late");
    expect(await within(board).findByRole("tree", { name: "Live agents" })).toBeInTheDocument();
    expect(within(board).getAllByText(WARMUP_LATE_TEXT)).toHaveLength(1);
    expect(screen.queryByText(WARMUP_LOADING_TEXT)).not.toBeInTheDocument();
    await refetch(harness, "ready");
    await waitFor(() => {
      expect(screen.queryByText(WARMUP_LATE_TEXT)).not.toBeInTheDocument();
    });
  });
});

describe("each agents widget while the server warms up", () => {
  const ids = ["agents-attention", "agents-status", "agents-usage", "overnight-report", "ai-spend"];
  it.each(ids)("%s: Loading agents…, busy, no content and no header count; then its content", async (id) => {
    const definition = getWidget(id);
    expect(definition).toBeDefined();
    if (definition === undefined) return;
    const harness = renderApp(<Panel definition={definition} privacy="off" size={{ w: 6, h: 5 }} />);
    const region = screen.getByRole("region", { name: definition.title });
    await answered(harness, [definition.sources[0]]);
    expect(within(region).getByText(WARMUP_LOADING_TEXT)).toBeInTheDocument();
    expect(region).toHaveAttribute("aria-busy", "true");
    expect(within(region).queryByText("Vega")).not.toBeInTheDocument();
    expect(within(region).queryByText(/\d/)).not.toBeInTheDocument(); // no count, no "0 live", no total yet
    await refetch(harness, "ready");
    await waitFor(() => {
      expect(within(region).queryByText(WARMUP_LOADING_TEXT)).not.toBeInTheDocument();
    });
    expect(region).not.toHaveAttribute("aria-busy");
    expect(within(region).queryAllByText(/\d/).length).toBeGreaterThan(0);
  });

  // 5.2 RW: the live board is held steady for every reader (api/steadyLive.ts): on a first load, a half-read "late"
  // board is Loading in the grid's Agents widget too (the late note only past the hold's cap: steadyLive.test.tsx)
  it("agents-status: a first load during late is Loading agents…, never the half-read rows", async () => {
    const definition = getWidget("agents-status");
    if (definition === undefined) throw new Error("agents-status");
    const harness = renderApp(<Panel definition={definition} privacy="off" size={{ w: 6, h: 5 }} />);
    await refetch(harness, "late");
    await answered(harness, ["agents-live"]);
    const region = screen.getByRole("region", { name: definition.title });
    expect(within(region).getByText(WARMUP_LOADING_TEXT)).toBeInTheDocument();
    expect(within(region).queryByText("Vega")).not.toBeInTheDocument();
    expect(within(region).queryByText(WARMUP_LATE_TEXT)).not.toBeInTheDocument();
  });

  it.each(ids.filter((id) => id !== "agents-status"))("%s: the late note above its content", async (id) => {
    const definition = getWidget(id);
    if (definition === undefined) throw new Error(id);
    const clock = movableClock();
    const harness = renderApp(<Panel definition={definition} privacy="off" size={{ w: 6, h: 5 }} />);
    await refetch(harness, "late");
    clock.pass(FIRST_HOLD_MS); // 5.2 RW: past the first-load hold (a held reader shows Loading until then)
    await refetch(harness, "late");
    const region = screen.getByRole("region", { name: definition.title });
    expect(await within(region).findByText(WARMUP_LATE_TEXT)).toBeInTheDocument();
    expect(region).not.toHaveAttribute("aria-busy");
  });

  it("second review R-M-1: late is not All clear (Needs attention) nor Nothing waits on you (Overnight)", async () => {
    const clock = movableClock();
    for (const id of ["agents-attention", "overnight-report"]) {
      const definition = getWidget(id);
      if (definition === undefined) throw new Error(id);
      const harness = renderApp(<Panel definition={definition} privacy="off" size={{ w: 6, h: 5 }} />);
      await refetch(harness, "late");
      const region = screen.getByRole("region", { name: definition.title });
      // 5.2 RW: held first (Loading, so no All clear either), then the late note past the first-load hold
      await answered(harness, [definition.sources[0]]);
      expect(within(region).getByText(WARMUP_LOADING_TEXT)).toBeInTheDocument();
      expect(within(region).queryByText(ALL_CLEAR_TEXT)).not.toBeInTheDocument();
      clock.pass(FIRST_HOLD_MS);
      await refetch(harness, "late");
      expect(await within(region).findByText(WARMUP_LATE_TEXT)).toBeInTheDocument();
      expect(within(region).queryByText(ALL_CLEAR_TEXT)).not.toBeInTheDocument();
      expect(within(region).queryByText("Nothing waits on you.")).not.toBeInTheDocument();
      if (id === "overnight-report")
        expect(within(region).getByText("Waiting on you: reading…")).toBeInTheDocument();
      expect(within(region).queryByText(/needs? you$/)).not.toBeInTheDocument(); // no header count
      harness.unmount();
    }
  });
});

describe("the sidebar badge while the server warms up", () => {
  it("shows no badge (not a 0, not the half-read count), then the count once ready", async () => {
    const harness = renderApp(<Shell />);
    const nav = screen.getByRole("navigation", { name: "Main" });
    await answered(harness, ["agents-attention"]);
    expect(within(nav).queryByTestId("agents-badge")).not.toBeInTheDocument();
    expect(within(nav).getByRole("button", { name: "Agents" })).toBeInTheDocument();
    await refetch(harness, "ready");
    const entry = await within(nav).findByRole("button", { name: "Agents, 1 needs attention" });
    expect(within(entry).getByTestId("agents-badge")).toHaveTextContent("1");
  });
});
