import { act, fireEvent, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import { useAlertHighlight } from "@/alerts/highlight";
import { countdown } from "@/lib/format";
import { agentsHandlers, CLOSED_TOGGLE, healthBody, liveBody, run } from "@/test/agents";
import { server } from "@/test/server";
import { PANEL_MATRIX, privateLeaks, renderWidget } from "../test-utils";
import { agentsReason, secondsNow } from "./common";
import def from "./index";

const PROJECTS = ["Orion-Secret-Project", "Vega-Private-Repo"];

const family = run({
  run_id: "r-main",
  project: PROJECTS[0] ?? null,
  children: [
    run({
      run_id: "r-sub",
      model: "claude-haiku-4-5",
      link: "subagent",
      project: PROJECTS[0] ?? null,
      tokens_today: 800,
      seconds_in_status: 12,
    }),
  ],
});
const waiting = run({
  run_id: "r-wait",
  kind: "antigravity",
  model: "gemini-3-pro",
  project: PROJECTS[1] ?? null,
  status: "waiting_input",
  pill: "waiting",
  waiting_for: "input",
  seconds_in_status: 3600,
  tokens_today: 0,
});
const body = liveBody([family, waiting]);
const board = () => screen.getByRole("tree", { name: "Live agents" });
/** B6b: the grid's families start closed; open every one (a click per closed item, outermost first). */
function openAll() {
  // (the same as @/test/agents openAllFamilies)
  for (let guard = 0; guard < 50; guard++) {
    const toggle = document.querySelector<HTMLElement>(CLOSED_TOGGLE);
    if (toggle === null) return;
    fireEvent.click(toggle);
  }
  throw new Error("a family did not open");
}
/** One tree item per run, depth first (opening every family first). */
const runRows = () => {
  openAll();
  return within(board()).getAllByRole("treeitem");
};

beforeEach(() => {
  globalThis.localStorage.clear(); // the remembered open families (mc.agents.tree.v1)
});

describe("agents-status: Panel states × privacy levels", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", async (state, privacy) => {
    renderWidget(
      def,
      { state, data: body, error: state === "unavailable" ? "unreachable" : undefined },
      privacy,
    );
    const panel = screen.getByRole("region", { name: "Agents" });
    if (state === "loading") {
      expect(panel).toHaveAttribute("aria-busy", "true");
      return;
    }
    if (state === "unavailable") {
      expect(within(panel).queryByRole("tree", { name: "Live agents" })).not.toBeInTheDocument();
      return;
    }
    expect(runRows()).toHaveLength(3);
    expect(within(panel).getByText("3 live")).toBeInTheDocument();
    if (state === "stale") expect(screen.getByRole("button", { name: /^Stale/ })).toBeInTheDocument();
    if (privacy === "off") {
      expect(screen.getAllByText(PROJECTS[0] ?? "")).toHaveLength(2);
      expect(screen.getByText(PROJECTS[1] ?? "")).toBeInTheDocument();
    } else {
      expect(privateLeaks(PROJECTS)).toEqual([]);
      expect(within(board()).getAllByRole("img", { name: "hidden" })).toHaveLength(3);
    }
    // the second source (health) answers "running": no collector note
    await screen.findByRole("region", { name: "Agents" });
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});

describe("agents-status: the board", () => {
  it("folds a subagent under its parent, with its link and model, and shows each run's pill, time and tokens", () => {
    renderWidget(def, { state: "ok", data: body });
    const [main, sub, wait] = runRows();
    expect(main).toHaveTextContent("claude-opus-4-6");
    expect(main).toHaveTextContent("Working");
    expect(main).toHaveTextContent("12.3K tok");
    expect(main).toHaveTextContent(countdown(75));
    expect(sub).toHaveTextContent("subagent · claude-haiku-4-5");
    expect(sub).toHaveAttribute("aria-level", "2");
    expect(main).toHaveAttribute("aria-level", "1");
    expect(main).toContainElement(sub as HTMLElement);
    expect(wait).toHaveTextContent("gemini-3-pro");
    expect(wait).toHaveTextContent("Waiting for you");
    expect(within(wait as HTMLElement).getByRole("img", { name: "Antigravity" })).toBeInTheDocument();
    // groups are the server's order; the family is one tree item at the top level
    const top = within(board())
      .getAllByRole("treeitem")
      .filter((li) => li.getAttribute("aria-level") === "1");
    expect(top).toHaveLength(2);
  });

  it("labels an enterprise-install run Claude (enterprise), told apart from Claude by its badge (A3d)", () => {
    const enterprise = run({ run_id: "r-3p", kind: "claude-code-3p", model: "claude-opus-5-5" });
    renderWidget(def, { state: "ok", data: liveBody([family, enterprise]) });
    const badge = screen.getByRole("img", { name: "Claude (enterprise)" });
    expect(badge).toHaveAttribute("title", "Claude (enterprise)");
    expect(badge).toHaveAttribute("data-kind", "claude-code-3p");
    const plain = screen.getAllByRole("img", { name: "Claude" });
    expect(plain.every((icon) => icon.getAttribute("data-kind") === "claude-code")).toBe(true);
  });

  it("shows the counts by status", () => {
    renderWidget(def, { state: "ok", data: body });
    const counts = screen.getByLabelText("Live agents by status");
    expect(counts).toHaveTextContent("Working2");
    expect(counts).toHaveTextContent("Waiting for you1");
    expect(counts).toHaveTextContent("Idle0");
  });

  it("a run the server already masked is a bar at every level, and one with no project says so", () => {
    const masked = liveBody([
      run({ run_id: "a", project: null, project_masked: true }),
      run({ run_id: "b", project: null, project_masked: false }),
    ]);
    renderWidget(def, { state: "ok", data: masked }, "off");
    expect(within(board()).getAllByRole("img", { name: "hidden" })).toHaveLength(1);
    expect(screen.getByText("No project")).toBeInTheDocument();
  });

  it("without a model it names the agent kind", () => {
    renderWidget(def, { state: "ok", data: liveBody([run({ model: null, kind: "codex" })]) });
    expect(board()).toHaveTextContent("Codex");
  });

  it("says when no agent is running", () => {
    renderWidget(def, { state: "ok", data: liveBody([]) });
    expect(screen.getByText("No agents running")).toBeInTheDocument();
    expect(screen.getByText("0 live")).toBeInTheDocument();
  });

  // 5.2 RW: one wording with the Agents page ("still loading", not "loading more")
  it("says 'still loading' while the board is partial", () => {
    renderWidget(def, { state: "ok", data: liveBody([family], { partial: true }) });
    expect(screen.getByText("2 live · still loading")).toBeInTheDocument();
  });
});

describe("agents-status: the collector note (the second source)", () => {
  it.each([
    ["not_running", true, "Collector not running: showing the last stored status."],
    ["unverified", true, "Something answered on the collector's port without a valid proof: ignored."],
    ["running", false, "The collector has not run yet: no agent data is stored."],
  ] as const)("collector %s, store present %s: %s", async (collector, present, text) => {
    server.use(
      ...agentsHandlers({
        health: healthBody({
          collector,
          store: { present, events: 0, max_seq: 0, bytes: 0, partial: false },
        }),
      }),
    );
    renderWidget(def, { state: "ok", data: body });
    expect(await screen.findByRole("status")).toHaveTextContent(text);
  });

  it("an unverified health answer shows no note at all (it is treated as no answer)", async () => {
    server.use(...agentsHandlers({ health: healthBody({ collector: "not_running" }), tamper: "no-proof" }));
    renderWidget(def, { state: "ok", data: body });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});

describe("agents-status: helpers", () => {
  it("maps the agents errors to fixed sentences and leaves others alone", () => {
    expect(agentsReason("no signer")).toMatch(/app secret/);
    expect(agentsReason("agents unavailable")).toMatch(/app secret/);
    expect(agentsReason("unverified answer")).toBe("The answer could not be verified: ignored.");
    expect(agentsReason("unauthorized")).toBe("The request was refused.");
    expect(agentsReason("something else")).toBeNull();
  });

  it("an unavailable source with a known reason shows the sentence", () => {
    renderWidget(def, { state: "unavailable", error: "no signer" }, "full");
    expect(screen.getByText(/needs the app secret/)).toBeInTheDocument();
  });

  it("time in status counts on from when the answer arrived", () => {
    expect(secondsNow(10, 1000, 6000)).toBe(15);
    expect(secondsNow(10, null, 6000)).toBe(10);
    expect(secondsNow(10, 6000, 1000)).toBe(10); // a clock that went back never subtracts
  });
});

describe("agents-status: the run a clicked notification was about (A4)", () => {
  it("marks that run's row on the board, a child included", () => {
    const child = run({ run_id: "r-child", link: "subagent", project: null });
    act(() => {
      useAlertHighlight.getState().show(["r-child"]);
    });
    renderWidget(def, { state: "ok", data: liveBody([run({ children: [child] })]) });
    // B6b: the closed family opens while the mark lasts, so the child's mark shows
    const items = within(board()).getAllByRole("treeitem");
    const marked = items.filter((item) => item.getAttribute("aria-current") === "true");
    expect(marked).toHaveLength(1);
    expect(marked[0]).toHaveTextContent("subagent");
    act(() => {
      useAlertHighlight.getState().clear();
    });
    // the mark is gone, and the family closes again (the grid's default)
    expect(
      within(board())
        .getAllByRole("treeitem")
        .filter((i) => i.getAttribute("aria-current") === "true"),
    ).toHaveLength(0);
    expect(within(board()).getAllByRole("treeitem")).toHaveLength(1);
  });
});

describe("agents-status: Open in Claude on the rows (B5)", () => {
  it("only a row with a desktop id has the button; the grid has no Details buttons (those are the page's)", () => {
    const desktop = "local_0a1b2c3d-0000-4000-8000-00000000abcd";
    renderWidget(def, {
      state: "ok",
      data: liveBody([
        run({ run_id: "r-desk", desktop_id: desktop }),
        run({ run_id: "r-cli", desktop_id: null }),
      ]),
    });
    expect(within(board()).getAllByRole("button", { name: "Open in Claude" })).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Run details" })).not.toBeInTheDocument();
  });
});

describe("agents-status: the run tree (B6b)", () => {
  const tree = liveBody([run({ run_id: "r-top", children: [run({ run_id: "r-kid", link: "subagent" })] })]);
  const toggle = () => {
    const button = document.querySelector<HTMLElement>(CLOSED_TOGGLE);
    expect(button).toHaveAttribute("aria-label", "Show the 1 runs under it");
    expect(button).toHaveAttribute("aria-hidden", "true"); // pointer-only: Right and Left open and close
    return button as HTMLElement;
  };

  it("the grid starts a family closed with its count; a click opens it, and the choice is remembered", () => {
    const first = renderWidget(def, { state: "ok", data: tree });
    const [top] = within(board()).getAllByRole("treeitem");
    expect(top).toHaveAttribute("aria-expanded", "false");
    expect(top).toHaveTextContent("1 inside");
    expect(top).toHaveAccessibleDescription("1 inside");
    fireEvent.click(toggle());
    expect(within(board()).getAllByRole("treeitem")).toHaveLength(2);
    expect(globalThis.localStorage.getItem("mc.agents.tree.v1:grid")).toBe('{"r-top":true}');
    first.unmount();
    renderWidget(def, { state: "ok", data: tree });
    expect(within(board()).getAllByRole("treeitem")).toHaveLength(2);
  });

  it("a planted or broken remembered value is ignored", () => {
    globalThis.localStorage.setItem("mc.agents.tree.v1:grid", '{"r-top":"yes","<img>":true}');
    renderWidget(def, { state: "ok", data: tree });
    expect(within(board()).getAllByRole("treeitem")).toHaveLength(1);
    globalThis.localStorage.setItem("mc.agents.tree.v1:grid", "{not json");
    fireEvent.click(toggle());
    expect(within(board()).getAllByRole("treeitem")).toHaveLength(2);
  });

  it("one tab stop: only the first item is in the tab order, and no row button is", () => {
    const desktop = "local_0a1b2c3d-0000-4000-8000-00000000abcd";
    renderWidget(def, {
      state: "ok",
      data: liveBody([run({ run_id: "a" }), run({ run_id: "b", desktop_id: desktop })]),
    });
    const [a, b] = within(board()).getAllByRole("treeitem");
    expect(a).toHaveAttribute("tabindex", "0");
    expect(b).toHaveAttribute("tabindex", "-1");
    expect(within(b as HTMLElement).getByRole("button", { name: "Open in Claude" })).toHaveAttribute(
      "tabindex",
      "-1",
    );
  });

  it("says how many runs the server left out of the tree", () => {
    const body = liveBody([run({ run_id: "a" })]);
    const data = {
      ...body,
      tree: { nodes: [], edges: [], pipelines: [], cut: { left_out: 7, cycles: 0 } },
    };
    renderWidget(def, { state: "ok", data });
    expect(screen.getByText("7 runs left out of the tree")).toBeInTheDocument();
  });
});
