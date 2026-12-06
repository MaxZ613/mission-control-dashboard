import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import { server } from "@/test/server";
import * as api from "./api";
import { LoopsSection, useLoopNav } from "./LoopsSection";
import { FIXTURES, loopsHandlers, must, rowOf } from "./testing";

/*
 * s5-loops-list fix round L1: how often each detail is read. The card's newest run polls at the list's pace while it
 * runs and not once it stopped; a history line never polls; an ended run is kept fresh (no re-read on a remount). The
 * real hook runs; the spy only records its arguments.
 */

vi.mock("./api", async (importOriginal) => {
  const real = await importOriginal<typeof import("./api")>();
  return { ...real, useLoop: vi.fn(real.useLoop) };
});

const ALL_DETAILS = Object.values(FIXTURES).map((f) => f.detail);

/** The arguments useLoop was last called with for `runId` (interval, ended). */
function lastCall(runId: string): [number | false | undefined, boolean | undefined] {
  const calls = vi.mocked(api.useLoop).mock.calls.filter(([id]) => id === runId);
  const call = must(calls.at(-1), `a useLoop call for ${runId}`);
  return [call[2], call[3]];
}

beforeEach(() => {
  resetStores();
  mockApi();
  useLoopNav.setState({ open: null, n: 0, last: null, mounted: 0 });
  vi.mocked(api.useLoop).mockClear();
});

describe("the task cards' detail polling", () => {
  it("a running newest run polls at the list's interval; a stopped one doesn't and is kept", async () => {
    // calendar: newest is setting up (running); pipeline: its only run is stopped
    const stoppedPipe = { ...rowOf("mid-loop"), status: "stopped" as const, stop_reason: "user" as const };
    server.use(...loopsHandlers({ rows: [rowOf("setting-up"), stoppedPipe], details: ALL_DETAILS }));
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    expect(lastCall(rowOf("setting-up").run_id)).toEqual([api.LOOPS_INTERVAL_MS, false]);
    expect(lastCall(stoppedPipe.run_id)).toEqual([false, true]);
  });

  it("history lines never poll and are kept", async () => {
    const ended = [rowOf("crash-streak"), rowOf("approved")];
    server.use(...loopsHandlers({ rows: [rowOf("pending"), ...ended], details: ALL_DETAILS }));
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    expect(vi.mocked(api.useLoop).mock.calls.some(([id]) => id === must(ended[0]).run_id)).toBe(false);
    await userEvent
      .setup()
      .click(
        within(screen.getByRole("list", { name: "Loops" })).getByRole("button", { name: "History (2)" }),
      );
    await waitFor(() => {
      for (const row of ended) expect(lastCall(row.run_id)).toEqual([false, true]);
    });
  });
});
