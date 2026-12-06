import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAlertHighlight } from "@/alerts/highlight";
import { AGENTS_RUN_KEY, type RunDetail } from "@/api/agents";
import { useSettings } from "@/settings";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import {
  agentsHandlers,
  attentionBody,
  attentionItem,
  DETAIL_DESKTOP_ID,
  DETAIL_RUN_ID,
  liveBody,
  run,
  runDetailBody,
  runDetailHandler,
} from "@/test/agents";
import { takeConsoleCalls } from "@/test/console-guard";
import { server } from "@/test/server";
import { privateLeaks } from "@/widgets/test-utils";
import { AgentsPage } from "./AgentsPage";
import { CAPPED_TEXT, DETAIL_ERROR_TEXT, NOT_FOUND_TEXT, sinceText, toolName } from "./RunDetail";
import { recordingOpener, setSessionOpener, useSessionSupport, type SessionLog } from "./session";

const MAIN = DETAIL_RUN_ID;
const CHILD = "0a1b2c3d-0000-4000-8000-000000000002";
const CLI = "0a1b2c3d-0000-4000-8000-000000000003";
const OLD = "0a1b2c3d-0000-4000-8000-000000000004";
const live = liveBody(
  [
    run({
      run_id: MAIN,
      desktop_id: DETAIL_DESKTOP_ID,
      children: [run({ run_id: CHILD, link: "subagent", project: "Orion" })],
    }),
    run({ run_id: CLI, project: "Vega", status: "waiting_input", pill: "waiting", desktop_id: null }),
  ],
  {},
  [run({ run_id: OLD, project: "Lyra", status: "idle", pill: "idle", stale: true })],
);
let seen: string[];
let log: SessionLog;
let onOpenGrid: ReturnType<typeof vi.fn<() => void>>;

function answer(id: string, privacy: string): RunDetail | null {
  if (id === MAIN) return runDetailBody({ privacy: privacy as RunDetail["privacy"] });
  if (id === CHILD)
    return runDetailBody({
      run: { run_id: CHILD, parent_run_id: MAIN, link: "subagent", desktop_id: null },
      children: [],
      children_total: 0,
    });
  return null;
}

beforeEach(() => {
  resetStores();
  mockApi();
  seen = [];
  log = { opened: [], answer: "opened" };
  setSessionOpener(recordingOpener(log));
  useSessionSupport.setState({ unsupportedAt: 0 });
  onOpenGrid = vi.fn<() => void>();
  server.use(
    ...agentsHandlers({ live, attention: attentionBody([attentionItem({ run_id: CLI, project: "Vega" })]) }),
    runDetailHandler(answer, seen),
  );
});
afterEach(() => {
  setSessionOpener(undefined);
  useAlertHighlight.getState().clear();
});

const region = (name: string) => screen.getByRole("region", { name });
const detailsButtons = () => screen.getAllByRole("button", { name: "Run details" });

let harness: ReturnType<typeof renderApp>;

async function showPage() {
  const user = userEvent.setup();
  harness = renderApp(<AgentsPage onOpenGrid={onOpenGrid} />);
  await screen.findByRole("tree", { name: "Live agents" });
  return user;
}

async function openDetail(user: ReturnType<typeof userEvent.setup>, index = 0) {
  await user.click(detailsButtons()[index] as HTMLElement);
  const panel = await screen.findByRole("region", { name: "Run details" });
  // (s4-ui: a closed fold's heading carries its one-line summary after the name)
  await within(panel).findByRole("heading", { name: /^Status history/ });
  return panel;
}

/** s4-ui: opens the closed folds of Run details by their names (each is closed by default). */
async function openFolds(user: ReturnType<typeof userEvent.setup>, panel: HTMLElement, ...names: string[]) {
  for (const name of names)
    await user.click(within(panel).getByRole("button", { name: new RegExp(`^${name}`), expanded: false }));
}

describe("the Agents page", () => {
  it("has its three sections: Needs you (the attention widget), Running now (the board) and Older, folded", async () => {
    const user = await showPage();
    expect(screen.getByRole("heading", { level: 1, name: "Agents" })).toBeInTheDocument();
    // (B7: the page reads one route more, so the attention list may come a moment after the board)
    expect(
      await within(region("Needs you")).findByRole("list", { name: "Needs attention, oldest first" }),
    ).toBeInTheDocument();
    const board = region("Running now");
    expect(within(board).getByRole("tree", { name: "Live agents" })).toBeInTheDocument();
    expect(within(board).queryByRole("button", { name: /older idle/ })).not.toBeInTheDocument();
    // s4-ui: Older is the page's own card, folded at first with its count; inside it no second "N older idle" fold
    const toggle = await screen.findByRole("button", { name: "Older 1" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("region", { name: "Older" })).not.toBeInTheDocument();
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const older = await screen.findByRole("region", { name: "Older" });
    expect(within(older).queryByRole("button", { name: /older idle/ })).not.toBeInTheDocument();
    expect(within(older).getByRole("tree", { name: "Older idle agents" })).toBeInTheDocument();
    expect(within(older).getAllByRole("button", { name: "Run details" })).toHaveLength(1);
  });

  it("offers the Agents grid preset as a layout", async () => {
    const user = await showPage();
    expect(screen.queryByRole("button", { name: "Edit layout" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Grid layout" }));
    expect(onOpenGrid).toHaveBeenCalledTimes(1);
  });

  it("an older section says so when nothing is older", async () => {
    server.use(...agentsHandlers({ live: liveBody([run({ run_id: MAIN })]) }));
    const user = await showPage();
    await user.click(await screen.findByRole("button", { name: "Older 0" }));
    expect(
      await within(await screen.findByRole("region", { name: "Older" })).findByText("No older runs."),
    ).toBeInTheDocument();
  });

  it("the desktop session's row has Open in Claude; a CLI row has none (never a guessed link)", async () => {
    const user = await showPage();
    const board = region("Running now");
    const opens = within(board).getAllByRole("button", { name: "Open in Claude" });
    expect(opens).toHaveLength(1);
    await user.click(opens[0] as HTMLElement);
    expect(log.opened).toEqual([DETAIL_DESKTOP_ID]);
  });
});

describe("the run detail", () => {
  it("opens beside the lists with the run's status history, tools, cost, children and permission decisions", async () => {
    const user = await showPage();
    const panel = await openDetail(user);
    expect(seen).toEqual([`/api/agents/run?id=${MAIN}&privacy=off`]);
    expect(detailsButtons()[0]).toHaveAttribute("aria-expanded", "true");
    expect(detailsButtons()[0]).toHaveAttribute("aria-controls", "agents-run-detail");
    // s4-ui: the rare sections start folded; every fact is still there once open
    await openFolds(user, panel, "Status history", "Tools", "Tokens and cost", "Permission decisions");

    const history = within(panel).getByRole("region", { name: "Status history" });
    const rows = within(history).getAllByRole("row").slice(1);
    expect(rows.map((r) => within(r).getAllByRole("cell")[0]?.textContent)).toEqual([
      "Working",
      "Waiting for approval · permission prompt",
      "Working",
    ]); // newest first
    expect(within(rows[0] as HTMLElement).getByText("12m so far")).toBeInTheDocument();
    expect(within(rows[1] as HTMLElement).getByText("2m")).toBeInTheDocument();

    const tools = within(panel).getByRole("region", { name: "Tools" });
    expect(within(tools).getByRole("cell", { name: "Tool #7e57ab" })).toBeInTheDocument();
    expect(within(tools).getByText("(1 denied)")).toBeInTheDocument();

    const usage = within(panel).getByRole("region", { name: "Tokens and cost" });
    expect(within(usage).getByText("$1.25")).toBeInTheDocument();
    expect(within(usage).getByText(/estimate \(subscription\) · since Nov 8/)).toBeInTheDocument();

    const children = within(panel).getByRole("region", { name: "Subagents and side sessions" });
    expect(within(children).getAllByRole("listitem")).toHaveLength(1);
    expect(within(children).queryByRole("button", { name: "Open in Claude" })).not.toBeInTheDocument();

    const approvals = within(panel).getByRole("region", { name: "Permission decisions" });
    const decided = within(approvals)
      .getAllByRole("row")
      .slice(1)
      .map((r) =>
        within(r)
          .getAllByRole("cell")
          .slice(0, 3)
          .map((c) => c.textContent),
      );
    expect(decided).toEqual([
      ["Auto mode", "Allowed", "3"],
      ["You", "Denied", "1"],
    ]);
  });

  it("its Open button hands the run's desktop id to the opener", async () => {
    const user = await showPage();
    const panel = await openDetail(user);
    await user.click(within(panel).getByRole("button", { name: "Open in Claude" }));
    expect(log.opened).toEqual([DETAIL_DESKTOP_ID]);
  });

  it("Close and Escape close it and put the focus back on the button that opened it", async () => {
    const user = await showPage();
    let panel = await openDetail(user);
    await user.click(within(panel).getByRole("button", { name: "Close details" }));
    expect(screen.queryByRole("region", { name: "Run details" })).not.toBeInTheDocument();
    expect(detailsButtons()[0]).toHaveFocus();
    expect(detailsButtons()[0]).toHaveAttribute("aria-expanded", "false");

    panel = await openDetail(user, 1);
    within(panel).getByRole("button", { name: "Close details" }).focus();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("region", { name: "Run details" })).not.toBeInTheDocument();
    expect(detailsButtons()[1]).toHaveFocus();
  });

  it("the run tree: the arrow keys, Home and End move between the runs; Enter opens one (B6b: a roving tabindex)", async () => {
    const user = await showPage();
    const tree = screen.getByRole("tree", { name: "Live agents" });
    const [first, second, third] = within(tree).getAllByRole("treeitem");
    // one tab stop per tree: the first item; the others and every row button are out of the tab order
    expect(first).toHaveAttribute("tabindex", "0");
    expect(second).toHaveAttribute("tabindex", "-1");
    expect(within(second as HTMLElement).getByRole("button", { name: "Run details" })).toHaveAttribute(
      "tabindex",
      "-1",
    );
    first?.focus();
    await user.keyboard("{ArrowUp}");
    expect(first).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(second).toHaveFocus();
    expect(second).toHaveAttribute("tabindex", "0");
    expect(first).toHaveAttribute("tabindex", "-1");
    await user.keyboard("{End}");
    expect(third).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(third).toHaveFocus();
    await user.keyboard("{Home}");
    expect(first).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(await screen.findByRole("region", { name: "Run details" })).toBeInTheDocument();
    expect(first).toHaveFocus(); // the focus stays in the tree, so the arrows keep working
    await user.keyboard("{ArrowDown}{Enter}");
    await waitFor(() => {
      expect(seen.at(-1)).toBe(`/api/agents/run?id=${CHILD}&privacy=off`);
    });
    await user.keyboard("{Escape}");
    expect(second).toHaveFocus();
  });

  it("the run tree: Left closes a family, then goes to the parent; Right opens it, then goes to the first child", async () => {
    const user = await showPage();
    const tree = screen.getByRole("tree", { name: "Live agents" });
    const [main, child] = within(tree).getAllByRole("treeitem");
    expect(main).toHaveAttribute("aria-expanded", "true"); // the page opens a family with a live run under it
    child?.focus();
    await user.keyboard("{ArrowLeft}");
    expect(main).toHaveFocus();
    await user.keyboard("{ArrowLeft}");
    expect(main).toHaveAttribute("aria-expanded", "false");
    expect(within(tree).getAllByRole("treeitem")).toHaveLength(2);
    expect(main).toHaveTextContent("1 inside");
    await user.keyboard("{ArrowRight}");
    expect(main).toHaveAttribute("aria-expanded", "true");
    await user.keyboard("{ArrowRight}");
    expect(within(tree).getAllByRole("treeitem")[1]).toHaveFocus();
  });

  it("the run tree: Tab from the focused item reaches its own buttons, never another row's", async () => {
    const user = await showPage();
    const tree = screen.getByRole("tree", { name: "Live agents" });
    const [main, child] = within(tree).getAllByRole("treeitem");
    main?.focus();
    await user.tab();
    expect(
      within(main as HTMLElement)
        .getAllByRole("button")
        .includes(document.activeElement as HTMLElement),
    ).toBe(true);
    expect(child?.contains(document.activeElement)).toBe(false);
  });

  it("the arrows stay in their list: from the board's last run they don't jump into the detail's children (review R5)", async () => {
    const user = await showPage();
    const panel = await openDetail(user);
    const board = detailsButtons().filter((b) => !panel.contains(b));
    const child = within(panel).getByRole("button", { name: "Run details" });
    board.at(-1)?.focus();
    await user.keyboard("{ArrowDown}");
    expect(board.at(-1)).toHaveFocus();
    await user.keyboard("{End}");
    expect(board.at(-1)).toHaveFocus();
    child.focus();
    await user.keyboard("{ArrowUp}");
    expect(child).toHaveFocus();
    await user.keyboard("{Home}");
    expect(child).toHaveFocus();
  });

  it("a run longer than one request reads says its counts cover the newest events (review R2)", async () => {
    server.use(runDetailHandler(() => runDetailBody({ events_capped: true }), seen));
    const user = await showPage();
    const panel = await openDetail(user);
    expect(within(panel).getByText(CAPPED_TEXT)).toBeInTheDocument();
    expect(within(panel).queryByText(/Still reading/)).not.toBeInTheDocument();
  });

  it("the usage window is the server's (review R6)", () => {
    expect(sinceText("2026-11-08T12:00:00.000Z", "en-US")).toBe("since Nov 8");
    expect(sinceText("not a time")).toBe("what the store keeps");
  });

  it("a child's Details button switches the panel to the child, which links back to its parent", async () => {
    const user = await showPage();
    const opener = detailsButtons()[0] as HTMLElement;
    const panel = await openDetail(user);
    const heading = () => within(panel).getByText("Run details", { selector: "[data-detail-heading]" });
    await user.click(
      within(within(panel).getByRole("region", { name: "Subagents and side sessions" })).getByRole("button", {
        name: "Run details",
      }),
    );
    await waitFor(() => {
      expect(seen.at(-1)).toBe(`/api/agents/run?id=${CHILD}&privacy=off`);
    });
    // b9b F7: the child's button is gone with the parent's detail: the focus is on the panel's heading, not <body>
    await waitFor(() => {
      expect(heading()).toHaveFocus();
    });
    await user.click(await within(panel).findByRole("button", { name: "Show its parent" }));
    await waitFor(() => {
      expect(seen.at(-1)).toBe(`/api/agents/run?id=${MAIN}&privacy=off`);
    });
    await waitFor(() => {
      expect(heading()).toHaveFocus();
    });
    // Escape still goes back to what opened the detail in the first place
    await user.keyboard("{Escape}");
    expect(opener).toHaveFocus();
  });

  it("names each run by its own id, apart from the project's # name two launches share (display fix round)", async () => {
    // the B7 hand check read the unlabelled PROJECT's "#cb7804" (every launch of one repo shares it) as a run id
    const ids: Record<string, string> = {
      [MAIN]: "c0ffee01-1111-4111-8111-111111111111",
      [CLI]: "beef0002-2222-4222-8222-222222222222",
    };
    server.use(
      runDetailHandler((id, privacy) => {
        const own = ids[id];
        const base = runDetailBody({ privacy: privacy as RunDetail["privacy"] });
        return own === undefined
          ? null
          : { ...base, run: { ...base.run, run_id: own, project: "#cb7804", project_hash: null } };
      }, seen),
    );
    const user = await showPage();
    const first = await openDetail(user);
    expect(within(first).getByText("#cb7804")).toBeInTheDocument();
    expect(within(first).getByTitle(ids[MAIN] as string)).toHaveTextContent(/^c0ffee01$/);
    await user.click(detailsButtons()[2] as HTMLElement); // the CLI run: another run of the same project
    await waitFor(() => {
      expect(within(region("Run details")).getByTitle(ids[CLI] as string)).toHaveTextContent(/^beef0002$/);
    });
    expect(within(region("Run details")).queryByTitle(ids[MAIN] as string)).not.toBeInTheDocument();
    expect(within(region("Run details")).getByText("#cb7804")).toBeInTheDocument();
  });

  it("an ended run's header pill says Ended (Failed when it failed), never a live status (s4-fix2)", async () => {
    // the hand check: status line "Ended", launch facts "Finished", and an "Idle" pill in the header
    let outcome = "success";
    const ended = (privacy: string): RunDetail => {
      const base = runDetailBody({ privacy: privacy as RunDetail["privacy"] });
      return {
        ...base,
        run: { ...base.run, status: "ended", pill: outcome === "fail" ? "failed" : "ended", outcome },
        children: [],
        children_total: 0,
        transitions: [
          ...base.transitions,
          { at: "2026-11-16T12:00:00.000Z", status: "ended", waiting_for: null, seconds: null },
        ],
      };
    };
    server.use(runDetailHandler((id, privacy) => (id === MAIN ? ended(privacy) : null), seen));
    const user = await showPage();
    let panel = await openDetail(user);
    // the pill is the one "Ended" outside the status history (whose last row says Ended too)
    const pills = (text: string) =>
      within(panel)
        .queryAllByText(text)
        .filter((el) => el.closest("table") === null);
    expect(pills("Ended")).toHaveLength(1);
    expect(pills("Idle")).toHaveLength(0);
    expect(pills("Working")).toHaveLength(0);
    outcome = "fail";
    await user.click(within(panel).getByRole("button", { name: "Close details" }));
    panel = await openDetail(user);
    await waitFor(() => {
      expect(pills("Failed")).toHaveLength(1);
    });
    expect(pills("Ended")).toHaveLength(0);
  });

  it("an ended run answered with a live pill (a server from before the fix) still shows Ended (s4-fix2)", async () => {
    server.use(
      runDetailHandler((id, privacy) => {
        if (id !== MAIN) return null;
        const base = runDetailBody({ privacy: privacy as RunDetail["privacy"] });
        const child = base.children[0] as RunDetail["children"][number];
        return {
          ...base,
          run: { ...base.run, status: "ended", pill: "idle", outcome: "success" },
          children: [{ ...child, status: "ended", pill: "idle" }],
        };
      }, seen),
    );
    const user = await showPage();
    const panel = await openDetail(user);
    expect(within(panel).queryAllByText("Idle")).toHaveLength(0);
    const children = within(panel).getByRole("region", { name: "Subagents and side sessions" });
    expect(within(children).getByText("Ended")).toBeInTheDocument();
  });

  it("a run the store no longer has says so", async () => {
    const user = await showPage();
    await user.click(detailsButtons()[2] as HTMLElement); // the CLI run: the handler answers not found
    const panel = await screen.findByRole("region", { name: "Run details" });
    expect(await within(panel).findByText(NOT_FOUND_TEXT)).toBeInTheDocument();
  });

  it("a run that goes away (wiped, pruned) drops its last answer: no names or tools stay on screen", async () => {
    let gone = false;
    server.use(runDetailHandler((id, privacy) => (gone ? null : answer(id, privacy)), seen));
    const user = await showPage();
    const panel = await openDetail(user);
    await openFolds(user, panel, "Tools");
    expect(within(panel).getByRole("cell", { name: "Tool #7e57ab" })).toBeInTheDocument();
    gone = true;
    await act(async () => {
      await harness.data.queryClient.invalidateQueries({ queryKey: [AGENTS_RUN_KEY] });
    });
    expect(await within(panel).findByText(NOT_FOUND_TEXT)).toBeInTheDocument();
    expect(within(panel).queryByText("Tool #7e57ab")).not.toBeInTheDocument();
    expect(within(panel).queryByText(/Showing the last answer/)).not.toBeInTheDocument();
    expect(within(panel).queryByRole("heading", { name: /^Status history/ })).not.toBeInTheDocument();
    expect(within(panel).queryByText("Tools")).not.toBeInTheDocument();
  });

  it("each child's Details button is described by its row (distinct for assistive tech)", async () => {
    const user = await showPage();
    const panel = await openDetail(user);
    const child = within(panel).getByRole("button", { name: "Run details" });
    expect(child).toHaveAccessibleDescription(/subagent/);
  });

  it("any other failure is one fixed sentence", async () => {
    server.use(runDetailHandler(() => ({ nonsense: true }) as unknown as RunDetail, seen));
    const user = await showPage();
    await user.click(detailsButtons()[0] as HTMLElement);
    // two retries with the query's backoff (1 s, 2 s) before the error shows
    expect(await screen.findByText(DETAIL_ERROR_TEXT, {}, { timeout: 6000 })).toBeInTheDocument();
    expect(seen).toHaveLength(3);
    expect(takeConsoleCalls().every((c) => c.includes("Unexpected response from /api/agents/run"))).toBe(
      true,
    );
  }, 10_000);

  it("at privacy semi the request says semi and the masked answer shows no name", async () => {
    useSettings.setState({ privacy: "semi" });
    const masked = (id: string, privacy: string) =>
      id === MAIN
        ? runDetailBody({
            privacy: privacy as RunDetail["privacy"],
            run: { project: null, project_masked: true, project_hash: null },
            tools: [{ tool: "other", calls: 2, failed: 0, denied: 0 }],
            children: [],
            children_total: 0,
          })
        : null;
    server.use(
      ...agentsHandlers({
        live: liveBody([run({ run_id: MAIN, project: null, project_masked: true, project_hash: null })]),
      }),
      runDetailHandler(masked, seen),
    );
    const user = await showPage();
    const panel = await openDetail(user);
    expect(seen).toEqual([`/api/agents/run?id=${MAIN}&privacy=semi`]);
    expect(privateLeaks(["Orion", "h:a1b2c3d4e5f60001"])).toEqual([]);
    await openFolds(user, panel, "Tools");
    expect(within(panel).getByRole("cell", { name: "Other tools" })).toBeInTheDocument();
    expect(privateLeaks(["Orion", "h:a1b2c3d4e5f60001"])).toEqual([]);
  });

  it("names tools: built-in as they are, a hash by its first digits, the folded row by what it is", () => {
    expect(toolName("Bash", "off")).toBe("Bash");
    expect(toolName("h:7e57ab1e00c0ffee", "off")).toBe("Tool #7e57ab");
    expect(toolName("other", "semi")).toBe("Other tools");
    expect(toolName("other", "full")).toBe("All tools (names hidden)");
  });
});

describe("a toast click (A4's highlight)", () => {
  it("marks the run on the page", async () => {
    await showPage();
    act(() => {
      useAlertHighlight.getState().show([CLI]);
    });
    const rows = within(region("Running now"))
      .getAllByRole("treeitem")
      .filter((li) => li.hasAttribute("data-highlighted"));
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveAttribute("aria-current", "true");
    // (B8c fix round: showPage waits for the board only; the Needs you widget's rows may land a moment later. B9a: the
    // panel is looked up inside the wait too, so neither the panel nor its row has to be there when the board is)
    await waitFor(() => {
      expect(within(region("Needs you")).getByRole("listitem")).toHaveAttribute("data-highlighted", "true");
    });
  });
});
