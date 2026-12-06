/* 5.3 E2b item 7: "Mark finished" in the run's details (the user, 2026-12-05: "make it go away without hiding it"). */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import { type RunDetail } from "@/api/agents";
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
import { FINISH_EXPLAINER, finishProblem } from "@/widgets/agents-status/HiddenRuns";
import { ApiError } from "@/api/client";
import { AgentsPage } from "./AgentsPage";

const MAIN = DETAIL_RUN_ID;
const board = liveBody([run({ run_id: MAIN, project: "Orion", status: "idle", pill: "idle" })]);
const idle = runDetailBody({ run: { status: "idle", pill: "idle" } });

function settingsRoute(
  answer: unknown = { ok: true, titles: false, labels: 0, hidden: 0, purged: 0 },
  status = 200,
) {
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
    runDetailHandler((id) => (id === MAIN ? idle : null)),
  );
});

async function openDetail(detail?: RunDetail) {
  if (detail !== undefined) server.use(runDetailHandler(() => detail));
  const user = userEvent.setup();
  renderApp(<AgentsPage />);
  await screen.findByRole("tree", { name: "Live agents" });
  await user.click(screen.getAllByRole("button", { name: "Run details" })[0] as HTMLElement);
  const panel = await screen.findByRole("region", { name: "Run details" });
  await within(panel).findByRole("heading", { name: /^Status history/ });
  return { user, panel };
}

describe("Run details: Mark finished (5.3 E2b item 7)", () => {
  it("is offered on an idle run, with its line, and sends the run with finished true", async () => {
    const bodies = settingsRoute();
    const { user, panel } = await openDetail();
    const button = within(panel).getByRole("button", { name: "Mark finished" });
    expect(button).toHaveAccessibleDescription(FINISH_EXPLAINER);
    expect(FINISH_EXPLAINER).toMatch(/without hiding it/);
    await user.click(button);
    await waitFor(() => {
      expect(bodies).toEqual([{ run_id: MAIN, finished: true }]);
    });
    expect(await within(panel).findByText(/^Moved to Finished\./)).toHaveAttribute("role", "status");
  });

  it("Undo sends finished false and says it is back in Running now", async () => {
    const bodies = settingsRoute();
    const { user, panel } = await openDetail();
    await user.click(within(panel).getByRole("button", { name: "Mark finished" }));
    await user.click(await within(panel).findByRole("button", { name: "Undo" }));
    await waitFor(() => {
      expect(bodies).toEqual([
        { run_id: MAIN, finished: true },
        { run_id: MAIN, finished: false },
      ]);
    });
    expect(await within(panel).findByText("Back in Running now.")).toBeInTheDocument();
  });

  it.each([
    ["working", "working"],
    ["waiting_input", "waiting"],
    ["ended", "ended"],
    ["idle", "done"],
  ] as const)("is not offered on a %s run shown as %s", async (status, pill) => {
    const { panel } = await openDetail(runDetailBody({ run: { status, pill } }));
    expect(within(panel).queryByRole("button", { name: "Mark finished" })).not.toBeInTheDocument();
  });

  it("a refusal (the run started working meanwhile) is one plain sentence", async () => {
    settingsRoute({ detail: { message: "x", error: "run busy" } }, 400);
    const { user, panel } = await openDetail();
    await user.click(within(panel).getByRole("button", { name: "Mark finished" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent(
      "It is working or waiting now, so it stays in Running now.",
    );
    expect(finishProblem(new ApiError(503, "x", "collector down"), true)).toMatch(/collector is not running/);
    expect(finishProblem(new Error("x"), false)).toBe("It could not be moved back.");
  });
});
