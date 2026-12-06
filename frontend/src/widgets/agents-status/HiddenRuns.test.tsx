import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { describe, expect, it } from "vitest";
import { agentsLiveSchema } from "@/api/agents";
import { ApiError } from "@/api/client";
import { AGENTS_BASE, liveBody, run, signedJson } from "@/test/agents";
import { server } from "@/test/server";
import { privateLeaks, renderWidget } from "../test-utils";
import { hideProblem } from "./HiddenRuns";
import def from "./index";

const A = "0a1b2c3d-0000-4000-8000-0000000000a1";
const B = "0a1b2c3d-0000-4000-8000-0000000000b2";
const LIVE_RUN = "0a1b2c3d-0000-4000-8000-0000000000c3";
const OLD = "0a1b2c3d-0000-4000-8000-0000000000d4";
const hiddenA = run({ run_id: A, project: "Lyra-Secret-Client", title: null });
const hiddenB = run({ run_id: B, project: "Vega-Private-Repo", title: null, status: "idle", pill: "idle" });
const board = [run({ run_id: LIVE_RUN, project: "Orion" })];
const older = [run({ run_id: OLD, project: "Deneb", status: "idle", pill: "idle", stale: true })];

function settingsRoute(
  answer: unknown = { ok: true, titles: false, labels: 0, hidden: 0, purged: 0 },
  status = 200,
): unknown[] {
  const bodies: unknown[] = [];
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
      bodies.push(await request.clone().json());
      return signedJson(request, answer, status);
    }),
  );
  return bodies;
}

const toggle = () => screen.getByRole("button", { name: /Hidden \(\d+\)/ });

describe("agents-status: Hidden (N) beside older idle (HR)", () => {
  it("shows nothing when no run is hidden", () => {
    renderWidget(def, { state: "ok", data: liveBody(board, {}, older) });
    expect(screen.getByRole("button", { name: /1 older idle/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Hidden/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Hidden runs" })).not.toBeInTheDocument();
  });

  it("is a folded line beside older idle that lists the hidden runs with Show again", async () => {
    const user = userEvent.setup();
    renderWidget(def, {
      state: "ok",
      data: liveBody(board, { hidden: [hiddenA, hiddenB], hidden_total: 2 }, older),
    });
    const line = toggle();
    expect(line).toHaveTextContent("Hidden (2)");
    expect(line).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByRole("button", { name: /1 older idle/ })).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Hidden runs" })).not.toBeInTheDocument();
    await user.click(line);
    expect(line).toHaveAttribute("aria-expanded", "true");
    const list = screen.getByRole("list", { name: "Hidden runs" });
    expect(line).toHaveAttribute("aria-controls", list.parentElement?.id);
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent("Lyra-Secret-Client");
    const again = within(rows[0] as HTMLElement).getByRole("button", { name: "Show again" });
    expect(again).toHaveAccessibleDescription(/Lyra-Secret-Client/);
    // the hidden runs are not on the board
    expect(
      within(screen.getByRole("tree", { name: "Live agents" })).queryByText("Lyra-Secret-Client"),
    ).toBeNull();
    await user.click(line);
    expect(screen.queryByRole("list", { name: "Hidden runs" })).not.toBeInTheDocument();
  });

  it("Show again sends the run with hidden false and keeps keyboard focus on the toggle", async () => {
    const bodies = settingsRoute();
    const user = userEvent.setup();
    renderWidget(def, {
      state: "ok",
      data: liveBody(board, { hidden: [hiddenA, hiddenB], hidden_total: 2 }),
    });
    await user.click(toggle());
    const again = screen.getAllByRole("button", { name: "Show again" })[0] as HTMLElement;
    await user.click(again);
    await waitFor(() => {
      expect(bodies).toEqual([{ run_id: A, hidden: false }]);
    });
    await waitFor(() => {
      expect(toggle()).toHaveFocus(); // (the row goes away; focus must not fall to the page body)
    });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("5.3 FX1: the grid's rows stay simple: Hide this run is only on the Agents page", () => {
    renderWidget(def, { state: "ok", data: liveBody(board, {}, older) });
    expect(screen.getByRole("tree", { name: "Live agents" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Hide this run" })).toBeNull();
  });

  it("after the last Show again, focus moves to the older idle toggle beside it", async () => {
    settingsRoute();
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: liveBody(board, { hidden: [hiddenA], hidden_total: 1 }, older) });
    await user.click(toggle());
    await user.click(screen.getByRole("button", { name: "Show again" }));
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /1 older idle/ })).toHaveFocus();
    });
  });

  it("after the last Show again with nothing older, focus moves to the card's heading", async () => {
    settingsRoute();
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: liveBody(board, { hidden: [hiddenA], hidden_total: 1 }) });
    await user.click(toggle());
    await user.click(screen.getByRole("button", { name: "Show again" }));
    await waitFor(() => {
      expect(screen.getByRole("heading", { level: 2 })).toHaveFocus();
    });
  });

  it("a refused Show again says so in one sentence", async () => {
    settingsRoute({ detail: { message: "x", error: "collector down" } }, 503);
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: liveBody(board, { hidden: [hiddenA], hidden_total: 1 }) });
    await user.click(toggle());
    await user.click(screen.getByRole("button", { name: "Show again" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The collector is not running, so it was not shown again.",
    );
    expect(toggle()).not.toHaveFocus(); // (refused: the row stays, so focus stays where it was)
  });

  it("stands alone when nothing is older, and says how many more the server did not list", async () => {
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: liveBody(board, { hidden: [hiddenA], hidden_total: 3 }) });
    expect(screen.queryByRole("button", { name: /older idle/ })).not.toBeInTheDocument();
    await user.click(toggle());
    expect(toggle()).toHaveTextContent("Hidden (3)");
    expect(screen.getByText("and 2 more")).toBeInTheDocument();
  });

  it.each(["semi", "full"] as const)(
    "names the hidden runs as the board does at privacy %s",
    async (privacy) => {
      const user = userEvent.setup();
      renderWidget(
        def,
        { state: "ok", data: liveBody(board, { hidden: [hiddenA], hidden_total: 1 }) },
        privacy,
      );
      await user.click(toggle());
      expect(screen.getByRole("list", { name: "Hidden runs" })).toBeInTheDocument();
      expect(privateLeaks(["Lyra-Secret-Client"])).toEqual([]);
    },
  );

  it("the Running now rows never carry Hide this run (it lives in the run's details only)", async () => {
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: liveBody(board, { hidden: [hiddenA], hidden_total: 1 }, older) });
    await user.click(screen.getByRole("button", { name: /1 older idle/ }));
    await user.click(toggle());
    expect(screen.queryByRole("button", { name: /Hide this run/ })).not.toBeInTheDocument();
  });

  it("an older server without the hidden fields, or a malformed list, is read as none hidden", () => {
    const base = liveBody(board);
    const old: Partial<typeof base> = { ...base };
    delete old.hidden;
    delete old.hidden_total;
    expect(agentsLiveSchema.parse(old)).toMatchObject({ hidden: [], hidden_total: 0 });
    expect(agentsLiveSchema.parse({ ...base, hidden: "nope", hidden_total: -1 })).toMatchObject({
      hidden: [],
      hidden_total: 0,
    });
  });
});

describe("hideProblem", () => {
  it("words each refusal plainly, for a hide and for Show again", () => {
    const down = new ApiError(503, "x", "collector down");
    const unknown = new ApiError(400, "x", "unknown run");
    expect(hideProblem(down, true)).toBe("The collector is not running, so it was not hidden.");
    expect(hideProblem(unknown, true)).toBe("This run is not on the board, so there is nothing to hide.");
    expect(hideProblem(unknown, false)).toBe("This run is no longer hidden.");
    expect(hideProblem(new Error("x"), true)).toBe("It could not be hidden.");
    expect(hideProblem(new ApiError(500, "x", "internal error"), false)).toBe("It could not be shown again.");
  });
});
