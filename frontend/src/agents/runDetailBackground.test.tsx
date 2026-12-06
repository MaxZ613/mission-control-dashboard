import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import { runDetailSchema, type RunDetail } from "@/api/agents";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import { agentsHandlers, DETAIL_RUN_ID, liveBody, run, runDetailBody, runDetailHandler } from "@/test/agents";
import { server } from "@/test/server";
import { AgentsPage } from "./AgentsPage";

/* 5.2 BG fix round (planner B): Run details says what the Running card says, for the run and for its children. */

const MAIN = DETAIL_RUN_ID;
const idle = { status: "idle", pill: "idle" } as const;

beforeEach(() => {
  resetStores();
  mockApi();
  server.use(...agentsHandlers({ live: liveBody([run({ run_id: MAIN, ...idle })]) }));
});

async function openDetail(detail: RunDetail) {
  server.use(runDetailHandler(() => detail));
  const user = userEvent.setup();
  renderApp(<AgentsPage />);
  await screen.findByRole("tree", { name: "Live agents" });
  await user.click(screen.getAllByRole("button", { name: "Run details" })[0] as HTMLElement);
  const panel = await screen.findByRole("region", { name: "Run details" });
  await within(panel).findByRole("heading", { name: /^Status history/ });
  return panel;
}

const head = (panel: HTMLElement) => panel.querySelector("[data-run-summary]") as HTMLElement;
const headPill = (panel: HTMLElement) => head(panel).querySelector("[data-tone]") as HTMLElement;
const statusLine = (panel: HTMLElement) => head(panel).querySelector("p") as HTMLElement;

function child(background: "tests" | "other" | null, status = "idle") {
  const base = runDetailBody().children[0];
  if (base === undefined) throw new Error("no child");
  return { ...base, status, pill: status === "idle" ? ("idle" as const) : ("working" as const), background };
}

describe("Run details for background work", () => {
  it("says tests running in the pill and the status line, with the dashed blue ring and its title", async () => {
    const panel = await openDetail(runDetailBody({ run: { ...idle, background: "tests" }, children: [] }));
    expect(headPill(panel)).toHaveTextContent("Waiting on tests");
    expect(headPill(panel)).toHaveAttribute("title", "A background test run is still going");
    expect(headPill(panel).className).toMatch(/bgTests/);
    expect(statusLine(panel).textContent).toMatch(/^Waiting on tests for /);
  });

  it("says background for other background work", async () => {
    const panel = await openDetail(runDetailBody({ run: { ...idle, background: "other" }, children: [] }));
    expect(headPill(panel)).toHaveTextContent("Idle · background");
    expect(headPill(panel).className).toMatch(/bgOther/);
    expect(statusLine(panel).textContent).toMatch(/^Idle · background for /);
  });

  it("is plain Idle with no background, when stale, from an older server, and on a working run", async () => {
    for (const runFields of [
      { ...idle, background: null },
      { ...idle, stale: true, background: "tests" as const },
      { ...idle },
      { status: "working", pill: "working" as const, background: "tests" as const },
    ]) {
      const panel = await openDetail(runDetailBody({ run: runFields, children: [] }));
      expect(headPill(panel)).not.toHaveAttribute("data-background");
      expect(statusLine(panel).textContent).not.toMatch(/·\s*(tests running|background) for/);
      document.body.innerHTML = "";
    }
  });

  it("rings a child waiting on its own test run, and no working child", async () => {
    const panel = await openDetail(
      runDetailBody({
        children: [
          child("tests"),
          { ...child("tests", "working"), run_id: "0a1b2c3d-0000-4000-8000-000000000003" },
        ],
        children_total: 2,
      }),
    );
    const rows = panel.querySelectorAll("[data-background]");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("Waiting on tests");
  });

  it("parses the field, and turns an unknown or missing value into none", () => {
    const good = runDetailSchema.parse(runDetailBody({ run: { ...idle, background: "tests" } }));
    expect(good.run.background).toBe("tests");
    const bad = runDetailSchema.parse(runDetailBody({ run: { ...idle, background: "pytest -q" as never } }));
    expect(bad.run.background).toBeNull();
    expect(runDetailSchema.parse(runDetailBody()).run.background ?? null).toBeNull();
  });
});
