import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import { type AgentsLive, type RunDetail } from "@/api/agents";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import {
  AGENTS_BASE,
  agentsHandlers,
  DETAIL_RUN_ID,
  liveBody,
  run,
  runDetailBody,
  runDetailHandler,
  signedJson,
} from "@/test/agents";
import { server } from "@/test/server";
import { HIDE_EXPLAINER } from "@/widgets/agents-status/HiddenRuns";
import { AgentsPage } from "./AgentsPage";

const MAIN = DETAIL_RUN_ID;
const board = liveBody([run({ run_id: MAIN, project: "Orion" })]);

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

beforeEach(() => {
  resetStores();
  mockApi();
  server.use(
    ...agentsHandlers({ live: board }),
    runDetailHandler((id) => (id === MAIN ? runDetailBody() : null)),
  );
});

async function openDetail(detail?: RunDetail) {
  if (detail !== undefined) server.use(runDetailHandler(() => detail));
  const user = userEvent.setup();
  const harness = renderApp(<AgentsPage />);
  await screen.findByRole("tree", { name: "Live agents" });
  await user.click(screen.getAllByRole("button", { name: "Run details" })[0] as HTMLElement);
  const panel = await screen.findByRole("region", { name: "Run details" });
  await within(panel).findByRole("heading", { name: /^Status history/ });
  return { user, panel, harness };
}

const moreToggle = (panel: HTMLElement) => within(panel).getByRole("button", { name: /^More/ });

describe("Run details: Hide this run (HR)", () => {
  it("is in the details' last fold, More, closed at first (5.3 FX1: and on the Running now row)", async () => {
    const { panel } = await openDetail();
    const toggle = moreToggle(panel);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent("hide this run");
    expect(within(panel).queryByRole("button", { name: "Hide this run" })).not.toBeInTheDocument();
    const boardCard = screen.getByRole("region", { name: "Running now" });
    expect(within(boardCard).getAllByRole("button", { name: "Hide this run" })).toHaveLength(1);
  });

  it("is a quiet button with the line under it, and sends the run with hidden true", async () => {
    const bodies = settingsRoute();
    const { user, panel } = await openDetail();
    await user.click(moreToggle(panel));
    const more = within(panel).getByRole("region", { name: "More" });
    const button = within(more).getByRole("button", { name: "Hide this run" });
    expect(button).toHaveAccessibleDescription(HIDE_EXPLAINER);
    expect(within(more).getByText(HIDE_EXPLAINER)).toBeInTheDocument();
    expect(HIDE_EXPLAINER).toBe(
      "Hides it from the board. Nothing is deleted; it comes back if it does anything new.",
    );
    await user.click(button);
    await waitFor(() => {
      expect(bodies).toEqual([{ run_id: MAIN, hidden: true }]);
    });
    expect(await within(more).findByRole("status")).toHaveTextContent("Hidden from the board.");
  });

  it("on the Agents page, Hidden (N) stands under Running now and Show again sends hidden false", async () => {
    server.use(
      ...agentsHandlers({ live: liveBody([], { hidden: [run({ run_id: MAIN })], hidden_total: 1 }) }),
    );
    const bodies = settingsRoute();
    const user = userEvent.setup();
    renderApp(<AgentsPage />);
    await user.click(await screen.findByRole("button", { name: "Hidden (1)" }));
    expect(screen.getByRole("list", { name: "Hidden runs" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show again" }));
    await waitFor(() => {
      expect(bodies).toEqual([{ run_id: MAIN, hidden: false }]);
    });
  });

  it("the More fold of a listed-hidden run says so and its button shows the run again", async () => {
    server.use(
      ...agentsHandlers({
        live: liveBody([run({ run_id: MAIN, project: "Orion" })], {
          hidden: [run({ run_id: MAIN })],
          hidden_total: 1,
        }),
      }),
    );
    const bodies = settingsRoute();
    const { user, panel } = await openDetail();
    expect(moreToggle(panel)).toHaveTextContent("hidden from the board");
    await user.click(moreToggle(panel));
    const more = within(panel).getByRole("region", { name: "More" });
    await user.click(within(more).getByRole("button", { name: "Show again" }));
    await waitFor(() => {
      expect(bodies).toEqual([{ run_id: MAIN, hidden: false }]);
    });
    expect(await within(more).findByRole("status")).toHaveTextContent("Back on the board.");
  });

  it("5.2 WU: a warm-up's half-read answer (nothing hidden read yet) never flips the fold to Hide", async () => {
    const answers: { live: AgentsLive } = {
      live: liveBody([run({ run_id: MAIN, project: "Orion" })], {
        hidden: [run({ run_id: MAIN })],
        hidden_total: 1,
      }),
    };
    server.use(...agentsHandlers(answers));
    const { panel, harness } = await openDetail();
    expect(moreToggle(panel)).toHaveTextContent("hidden from the board");
    answers.live = { ...liveBody([]), warmup: "late", partial: true }; // a restarted backend's half-read board
    await act(async () => {
      await harness.data.queryClient.refetchQueries({ queryKey: ["agents-live"] });
      await new Promise((resolve) => setTimeout(resolve, 50)); // let the page draw it
    });
    expect(moreToggle(panel)).toHaveTextContent("hidden from the board");
  });

  it("an ended run has no More fold (it is not on the board)", async () => {
    const { panel } = await openDetail(
      runDetailBody({ run: { status: "ended", pill: "ended", outcome: "success" } }),
    );
    expect(within(panel).queryByRole("button", { name: /^More/ })).not.toBeInTheDocument();
  });

  it("a refused hide says why in one sentence and changes nothing", async () => {
    settingsRoute({ detail: { message: "x", error: "unknown run" } }, 400);
    const { user, panel } = await openDetail();
    await user.click(moreToggle(panel));
    const more = within(panel).getByRole("region", { name: "More" });
    await user.click(within(more).getByRole("button", { name: "Hide this run" }));
    expect(await within(more).findByRole("alert")).toHaveTextContent(
      "This run is not on the board, so there is nothing to hide.",
    );
    expect(within(more).queryByRole("status")).not.toBeInTheDocument();
    expect(within(more).getByRole("button", { name: "Hide this run" })).toBeEnabled();
  });
});

/* --- 5.3 FX1: "Hide this run" on the Running now row, with its undo ------------------------------------------------ */
describe("Running now row: Hide this run (5.3 FX1)", () => {
  const OTHER = "0a1b2c3d-0000-4000-8000-0000000000e5";
  const orion = run({ run_id: MAIN, project: "Orion" });
  const vega = run({ run_id: OTHER, project: "Vega", status: "idle", pill: "idle" });

  /** The collector as the settings route changes it: a hidden run leaves the board and joins the hidden list. */
  function liveCollector(
    answer: unknown = { ok: true, titles: false, labels: 0, hidden: 1, purged: 0 },
    status = 200,
  ) {
    const answers: { live: AgentsLive } = { live: liveBody([orion, vega]) };
    const bodies: { run_id: string; hidden: boolean }[] = [];
    server.use(
      ...agentsHandlers(answers),
      http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
        const body = (await request.clone().json()) as { run_id: string; hidden: boolean };
        bodies.push(body);
        if (status === 200)
          answers.live = body.hidden
            ? liveBody([vega], { hidden: [orion], hidden_total: 1 })
            : liveBody([orion, vega]);
        return signedJson(request, answer, status);
      }),
    );
    return bodies;
  }

  const boardCard = () => screen.getByRole("region", { name: "Running now" });
  const liveTree = () => within(boardCard()).getByRole("tree", { name: "Live agents" });

  it("hides from the row: the same call, the row leaves, Hidden (1) lists it, and Undo brings it back", async () => {
    const bodies = liveCollector();
    const user = userEvent.setup();
    renderApp(<AgentsPage />);
    await screen.findByRole("tree", { name: "Live agents" });
    const rows = within(liveTree()).getAllByRole("treeitem");
    expect(rows).toHaveLength(2);
    const button = within(rows[0] as HTMLElement).getByRole("button", { name: "Hide this run" });
    expect(button).toHaveAccessibleDescription(/Orion/);
    await user.click(button);
    await waitFor(() => {
      expect(bodies).toEqual([{ run_id: MAIN, hidden: true }]);
    });
    await waitFor(() => {
      expect(within(liveTree()).queryByText("Orion")).toBeNull();
    });
    expect(within(liveTree()).getByText("Vega")).toBeInTheDocument();
    const note = within(boardCard()).getByRole("status");
    expect(note).toHaveTextContent("Hidden from the board.");
    const undo = within(note).getByRole("button", { name: "Undo" });
    expect(undo).toHaveFocus(); // the row is gone: keyboard focus moves to Undo, never the page body
    await user.click(within(boardCard()).getByRole("button", { name: "Hidden (1)" }));
    expect(within(screen.getByRole("list", { name: "Hidden runs" })).getByText("Orion")).toBeInTheDocument();
    await user.click(undo);
    await waitFor(() => {
      expect(bodies).toEqual([
        { run_id: MAIN, hidden: true },
        { run_id: MAIN, hidden: false },
      ]);
    });
    expect(await within(liveTree()).findByText("Orion")).toBeInTheDocument();
    await waitFor(() => {
      // the Undo button is gone: keyboard focus lands on the row that came back
      expect(liveTree().querySelector(`[role="treeitem"][data-run-item="${MAIN}"]`)).toHaveFocus();
    });
    expect(within(boardCard()).getByRole("status")).toHaveTextContent("Back on the board.");
    expect(within(boardCard()).queryByRole("button", { name: /Hidden \(/ })).toBeNull();
  });

  it("shown again from Hidden (1) instead of Undo, the Undo line goes (never a stale 'Hidden from the board')", async () => {
    const bodies = liveCollector();
    const user = userEvent.setup();
    renderApp(<AgentsPage />);
    await screen.findByRole("tree", { name: "Live agents" });
    const first = within(liveTree()).getAllByRole("treeitem")[0] as HTMLElement;
    await user.click(within(first).getByRole("button", { name: "Hide this run" }));
    expect(await within(boardCard()).findByRole("button", { name: "Undo" })).toBeInTheDocument();
    await user.click(within(boardCard()).getByRole("button", { name: "Hidden (1)" }));
    await user.click(
      within(screen.getByRole("list", { name: "Hidden runs" })).getByRole("button", { name: "Show again" }),
    );
    await waitFor(() => {
      expect(bodies).toEqual([
        { run_id: MAIN, hidden: true },
        { run_id: MAIN, hidden: false },
      ]);
    });
    expect(await within(liveTree()).findByText("Orion")).toBeInTheDocument();
    await waitFor(() => {
      expect(within(boardCard()).queryByText(/Hidden from the board/)).toBeNull();
    });
    expect(within(boardCard()).queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it("is on top-level rows only: a run lower in a family is hidden from its details", async () => {
    const CHILD = "0a1b2c3d-0000-4000-8000-0000000000f6";
    server.use(
      ...agentsHandlers({
        live: liveBody([
          run({
            run_id: MAIN,
            project: "Orion",
            children: [run({ run_id: CHILD, project: "Orion", link: "subagent", title: "Explore" })],
          }),
        ]),
      }),
    );
    renderApp(<AgentsPage />);
    await screen.findByRole("tree", { name: "Live agents" });
    const parent = liveTree().querySelector<HTMLElement>(`[data-run-item="${MAIN}"]`) as HTMLElement;
    const child = liveTree().querySelector<HTMLElement>(`[data-run-item="${CHILD}"]`) as HTMLElement;
    expect(child).not.toBeNull();
    expect(within(child).queryByRole("button", { name: "Hide this run" })).toBeNull();
    expect(within(child).getByRole("button", { name: "Run details" })).toBeInTheDocument();
    // the parent's own row (its first button row, not the child's inside it) has the hide
    expect(within(parent).getAllByRole("button", { name: "Hide this run" })).toHaveLength(1);
  });

  it("is reached by keyboard from the focused row and works with Enter", async () => {
    const bodies = liveCollector();
    const user = userEvent.setup();
    renderApp(<AgentsPage />);
    await screen.findByRole("tree", { name: "Live agents" });
    const first = within(liveTree()).getAllByRole("treeitem")[0] as HTMLElement;
    first.focus();
    const hide = within(first).getByRole("button", { name: "Hide this run" });
    for (let i = 0; i < 4 && document.activeElement !== hide; i++) await user.tab();
    expect(hide).toHaveFocus();
    await user.keyboard("{Enter}");
    await waitFor(() => {
      expect(bodies).toEqual([{ run_id: MAIN, hidden: true }]);
    });
    expect(await within(boardCard()).findByRole("button", { name: "Undo" })).toHaveFocus();
  });

  it("a refused hide says why in one sentence and the row stays", async () => {
    liveCollector({ detail: { message: "x", error: "collector down" } }, 503);
    const user = userEvent.setup();
    renderApp(<AgentsPage />);
    await screen.findByRole("tree", { name: "Live agents" });
    const first = within(liveTree()).getAllByRole("treeitem")[0] as HTMLElement;
    await user.click(within(first).getByRole("button", { name: "Hide this run" }));
    expect(await within(boardCard()).findByRole("alert")).toHaveTextContent(
      "The collector is not running, so it was not hidden.",
    );
    expect(within(boardCard()).queryByRole("button", { name: "Undo" })).toBeNull();
    expect(within(liveTree()).getByText("Orion")).toBeInTheDocument();
  });
});
