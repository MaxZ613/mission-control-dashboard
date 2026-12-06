import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAlertHighlight } from "@/alerts/highlight";
import type { LaunchItem, RunDetail } from "@/api/agents";
import { useSettings } from "@/settings";
import { OpenSettingsContext } from "@/shell/settingsLink";
import { Shell } from "@/shell/Shell";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import {
  agentsHandlers,
  attentionBody,
  attentionItem,
  DETAIL_RUN_ID,
  LAUNCH_ID,
  launchesBody,
  launchItem,
  liveBody,
  NO_PIPELINE,
  run,
  runDetailBody,
  runDetailHandler,
} from "@/test/agents";
import { server } from "@/test/server";
import { NowContext } from "@/widgets/clock";
import { PrivacyProvider } from "@/widgets/privacy";
import { AgentsPage, CARDS_KEY } from "./AgentsPage";
import { FOLDS_KEY, LAUNCHED_KEY } from "./Fold";
import {
  groupLaunches,
  LaunchedList,
  NO_LAUNCHES_TEXT,
  PIPELINE_RECENT_MS,
  pipelineRecent,
  pipelineSummary,
  UNAPPROVED_LAUNCH_TEXT,
} from "./launch";
import { approvalsSummary, historySummary, ranSeconds, toolsSummary } from "./RunDetail";

/* s4-ui: the folds of Run details, its summary card, the Launched groups, the page's cards and jump row. */

const MAIN = DETAIL_RUN_ID;
const CHILD = "0a1b2c3d-0000-4000-8000-000000000002";
const CLI = "0a1b2c3d-0000-4000-8000-000000000003";
const OLD = "0a1b2c3d-0000-4000-8000-000000000004";
const PIPE = "9f8e7d6c-0000-4000-8000-0000000000b1";
const NOW = Date.parse("2026-11-16T12:00:00.000Z");

const live = liveBody(
  [
    run({ run_id: MAIN, children: [run({ run_id: CHILD, link: "subagent" })] }),
    run({ run_id: CLI, project: "Vega", status: "waiting_input", pill: "waiting" }),
  ],
  {},
  [run({ run_id: OLD, project: "Lyra", status: "idle", pill: "idle", stale: true })],
);
const attention = attentionBody([attentionItem({ run_id: CLI, project: "Vega" })]);

/** A launched run's detail: a pipeline's review step with its verdict (the agent's claim). */
const ownedLaunch = {
  launch_id: LAUNCH_ID,
  template_id: "second-reviewer",
  template_version: "a".repeat(64),
  launched_at: "2026-11-16T10:00:00.000Z",
  ended_at: null,
  status: "running" as const,
  stop_by: null,
  outcome: null,
  end_reason: null,
  num_turns: null,
  total_cost_usd: null,
  duration_ms: null,
  is_error: null,
  subtype: null,
  denied: {},
  report_path: null,
  report_exists: null,
  base_commit: null,
  permission_mode: "acceptEdits",
  max_turns: null,
  may_run_commands: false,
  resumed_from_launch: null,
  fix_round: 1,
  brief_path: null,
  slot: null,
  ...NO_PIPELINE,
  pipeline_id: PIPE,
  step: "second-reviewer" as const,
  verdict: "changes" as const,
};

function detailFor(id: string, privacy: string): RunDetail | null {
  if (id === MAIN) return runDetailBody({ privacy: privacy as RunDetail["privacy"], launch: ownedLaunch });
  if (id === CHILD)
    return runDetailBody({ run: { run_id: CHILD, parent_run_id: MAIN }, children: [], children_total: 0 });
  return null;
}

beforeEach(() => {
  resetStores();
  mockApi();
  server.use(...agentsHandlers({ live, attention }), runDetailHandler(detailFor));
});
afterEach(() => {
  useAlertHighlight.getState().clear();
  vi.restoreAllMocks();
});

const page = () =>
  renderApp(
    <NowContext value={NOW}>
      <AgentsPage />
    </NowContext>,
  );

async function openMainDetail(user: ReturnType<typeof userEvent.setup>) {
  await screen.findByRole("tree", { name: "Live agents" });
  await user.click(screen.getAllByRole("button", { name: "Run details" })[0] as HTMLElement);
  const panel = await screen.findByRole("region", { name: "Run details" });
  await within(panel).findByRole("heading", { name: /^Status history/ });
  return panel;
}

const foldButton = (panel: HTMLElement, name: string) =>
  within(panel).getByRole("button", { name: new RegExp(`^${name}`) });

describe("Run details: folds", () => {
  it("Launched by Mission Control and Subagents start open; the rare four closed, each with one summary line", async () => {
    const user = userEvent.setup();
    page();
    const panel = await openMainDetail(user);
    for (const name of ["Launched by Mission Control", "Subagents and side sessions"]) {
      const button = foldButton(panel, name);
      expect(button).toHaveAttribute("aria-expanded", "true");
      expect(document.getElementById(button.getAttribute("aria-controls") ?? "")).toBeInTheDocument();
      expect(button.closest("h3")).not.toBeNull(); // a real heading holds the button (never a summary element)
    }
    const closed: [string, string][] = [
      ["Status history", "Status history 3 changes, now Working"],
      ["Tools", "Tools 12 calls, 2 failed"],
      ["Tokens and cost", "Tokens and cost 73.1K tokens · $1.25"],
      ["Permission decisions", "Permission decisions 4 decisions, 1 denied"],
    ];
    for (const [name, full] of closed) {
      const button = foldButton(panel, name);
      expect(button).toHaveAttribute("aria-expanded", "false");
      expect(button).not.toHaveAttribute("aria-controls"); // nothing to control: the content is unmounted
      expect(button).toHaveAccessibleName(full);
      // the region keeps its plain name, open or closed
      expect(within(panel).getByRole("region", { name })).toBeInTheDocument();
    }
    expect(within(panel).queryByRole("table", { name: /./ })).toBeNull();
    expect(within(panel).queryByText("Read")).not.toBeInTheDocument(); // the tools table is not there yet
    await user.click(foldButton(panel, "Tools"));
    expect(foldButton(panel, "Tools")).toHaveAttribute("aria-expanded", "true");
    expect(foldButton(panel, "Tools")).toHaveAccessibleName("Tools"); // the summary goes once it is open
    expect(within(panel).getByRole("cell", { name: "Read" })).toBeInTheDocument();
  });

  it("a fold's state is remembered per section, not per run: open Tools, open another run, Tools is open", async () => {
    const user = userEvent.setup();
    page();
    const panel = await openMainDetail(user);
    await user.click(foldButton(panel, "Tools"));
    expect(JSON.parse(globalThis.localStorage.getItem(FOLDS_KEY) ?? "{}")).toEqual({ tools: true });
    // the child's own detail: Tools is open there too, Status history still closed
    await user.click(within(panel).getByRole("button", { name: "Run details" }));
    await within(panel).findByRole("button", { name: "Show its parent" });
    expect(foldButton(panel, "Tools")).toHaveAttribute("aria-expanded", "true");
    expect(foldButton(panel, "Status history")).toHaveAttribute("aria-expanded", "false");
    // and back on the parent, a fold closed by hand stays closed (by its stable id)
    await user.click(within(panel).getByRole("button", { name: "Show its parent" }));
    await user.click(await within(panel).findByRole("button", { name: /^Subagents and side sessions/ }));
    expect(JSON.parse(globalThis.localStorage.getItem(FOLDS_KEY) ?? "{}")).toEqual({
      tools: true,
      children: false,
    });
  });

  it("the summaries say what is inside, in words, with none recorded said so", () => {
    const base = runDetailBody();
    expect(historySummary(base)).toBe("3 changes, now Working");
    expect(historySummary({ ...base, transitions: [], transitions_total: 0 })).toBe("none recorded");
    expect(historySummary({ ...base, transitions: base.transitions.slice(0, 1), transitions_total: 1 })).toBe(
      "1 change, now Working",
    );
    expect(toolsSummary(base)).toBe("12 calls, 2 failed");
    expect(toolsSummary({ ...base, tools: [], tool_calls: 0 })).toBe("no calls");
    expect(
      toolsSummary({ ...base, tools: [{ tool: "Read", calls: 1, failed: 0, denied: 0 }], tool_calls: 1 }),
    ).toBe("1 call, 0 failed");
    expect(approvalsSummary(base)).toBe("4 decisions, 1 denied");
    expect(approvalsSummary({ ...base, approvals: [] })).toBe("none recorded");
    expect(
      approvalsSummary({ ...base, approvals: [base.approvals[0] as RunDetail["approvals"][number]] }),
    ).toBe("3 decisions");
  });

  it("A4: a highlighted child holds the Subagents fold open even after the viewer closed it", async () => {
    const user = userEvent.setup();
    page();
    const panel = await openMainDetail(user);
    await user.click(foldButton(panel, "Subagents and side sessions"));
    expect(foldButton(panel, "Subagents and side sessions")).toHaveAttribute("aria-expanded", "false");
    act(() => {
      useAlertHighlight.getState().show([CHILD]);
    });
    expect(foldButton(panel, "Subagents and side sessions")).toHaveAttribute("aria-expanded", "true");
    await user.click(foldButton(panel, "Subagents and side sessions")); // closable for now while forced
    expect(foldButton(panel, "Subagents and side sessions")).toHaveAttribute("aria-expanded", "false");
  });
});

describe("Run details: the summary card", () => {
  it("holds the status, name, started and how long, cost, template and step, the verdict as a claim, and the actions", async () => {
    server.use(
      ...agentsHandlers({
        live,
        attention,
        launches: launchesBody({
          running: 1,
          launches: [launchItem({ run_id: MAIN, template_id: "second-reviewer", status: "running" })],
        }),
      }),
    );
    const user = userEvent.setup();
    page();
    const panel = await openMainDetail(user);
    const card = panel.querySelector<HTMLElement>("[data-run-summary]") as HTMLElement;
    expect(card).toHaveTextContent("Working for 12m");
    expect(card).toHaveTextContent(/started \w{3} \d\d:\d\d/);
    expect(card).toHaveTextContent("running 2h"); // live: since it started (10:00 → 12:00)
    expect(card).toHaveTextContent("cost $1.25");
    expect(card).toHaveTextContent("second-reviewer· Review · round 1");
    expect(within(card).getByText("changes (agent's claim)")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "Open in Claude" })).toBeInTheDocument();
    // Stop: the run's launch is in the cached launches answer and running; it asks first
    await user.click(await within(card).findByRole("button", { name: "Stop second-reviewer" }));
    expect(await screen.findByRole("dialog", { name: "Stop this run?" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Keep running" }));
  });

  it("no Stop when the launch is not in the launches answer (no fetch of its own)", async () => {
    const user = userEvent.setup();
    page();
    const panel = await openMainDetail(user);
    const card = panel.querySelector<HTMLElement>("[data-run-summary]") as HTMLElement;
    expect(within(card).queryByRole("button", { name: /^Stop/ })).toBeNull();
  });

  it("the cost is masked at privacy full, as in the Tokens fold", async () => {
    useSettings.setState({ privacy: "full" });
    const user = userEvent.setup();
    page();
    const panel = await openMainDetail(user);
    expect(panel).not.toHaveTextContent("$1.25");
  });

  it("how long: live since it started; ended, the launch's Took, else last active − started; unknown is none", () => {
    const base = runDetailBody();
    expect(ranSeconds(base, NOW)).toBe(7200);
    const ended = { ...base, run: { ...base.run, status: "ended" } };
    expect(ranSeconds(ended, NOW)).toBe(7140); // 10:00 → 11:59
    expect(ranSeconds({ ...ended, launch: { ...ownedLaunch, duration_ms: 61_000 } }, NOW)).toBe(61);
    expect(ranSeconds({ ...ended, run: { ...ended.run, started: null } }, NOW)).toBeNull();
    expect(ranSeconds({ ...base, run: { ...base.run, started: null } }, NOW)).toBeNull();
  });

  it("Show in list focuses the run's tree item, opening its family first", async () => {
    const user = userEvent.setup();
    page();
    await screen.findByRole("tree", { name: "Live agents" });
    const tree = screen.getByRole("tree", { name: "Live agents" });
    const main = within(tree).getAllByRole("treeitem")[0] as HTMLElement;
    main.focus();
    await user.keyboard("{ArrowLeft}"); // close MAIN's family: the child is out of the tree now
    expect(within(tree).getAllByRole("treeitem")).toHaveLength(2);
    await user.click(within(main).getByRole("button", { name: "Run details" }));
    const panel = await screen.findByRole("region", { name: "Run details" });
    await user.click(await within(panel).findByRole("button", { name: "Run details" })); // the child's
    await user.click(await within(panel).findByRole("button", { name: "Show in list" }));
    await waitFor(() => {
      expect(document.activeElement).toHaveAttribute("data-run-item", CHILD);
    });
    expect(within(tree).getAllByRole("treeitem")).toHaveLength(3);
    // b9b F2: the family the reveal holds open can be closed again: ArrowLeft on the child moves to its parent, the
    // next ArrowLeft closes the family, and the third moves on (MAIN is a top item: the focus stays)
    await user.keyboard("{ArrowLeft}");
    expect(document.activeElement).toBe(main);
    await user.keyboard("{ArrowLeft}");
    expect(within(tree).getAllByRole("treeitem")).toHaveLength(2);
    expect(main).toHaveAttribute("aria-expanded", "false");
    await user.keyboard("{ArrowRight}"); // and opens again
    expect(within(tree).getAllByRole("treeitem")).toHaveLength(3);
  });

  it("Show in list on a launched run focuses its Launched row, opening its card and group first", async () => {
    server.use(
      ...agentsHandlers({
        live,
        attention,
        launches: launchesBody({
          launches: [
            launchItem({ run_id: MAIN, status: "ended", end_reason: "completed", outcome: "success" }),
          ],
        }),
      }),
    );
    globalThis.localStorage.setItem(CARDS_KEY, '{"launched":false}');
    const user = userEvent.setup();
    page();
    const panel = await openMainDetail(user);
    expect(screen.queryByRole("region", { name: "Launched" })).not.toBeInTheDocument();
    await user.click(within(panel).getByRole("button", { name: "Show in list" }));
    const launched = await screen.findByRole("region", { name: "Launched" });
    await waitFor(() => {
      expect(document.activeElement).toBe(within(launched).getByRole("button", { name: "Details of smoke" }));
    });
    // (review R1) opening another run's detail keeps what the reveal opened, so the button used stays on the page
    const tree = screen.getByRole("tree", { name: "Live agents" });
    const child = within(tree).getAllByRole("treeitem")[1] as HTMLElement;
    await user.click(within(child).getAllByRole("button", { name: "Run details" })[0] as HTMLElement);
    expect(screen.getByRole("region", { name: "Launched" })).toBeInTheDocument();
    const details = within(screen.getByRole("region", { name: "Launched" })).getByRole("button", {
      name: "Details of smoke",
    });
    await user.click(details);
    expect(screen.getByRole("region", { name: "Launched" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(document.activeElement).toBe(details);
  });

  it("Show in list again reopens a card the viewer closed: the same run, then a sibling (second review M1)", async () => {
    server.use(
      ...agentsHandlers({
        live,
        attention,
        launches: launchesBody({
          launches: [
            launchItem({ run_id: MAIN, status: "ended", end_reason: "completed", outcome: "success" }),
            launchItem({
              launch_id: "1b2c3d4e-0000-4000-8000-0000000000c2",
              run_id: CHILD,
              status: "ended",
              end_reason: "completed",
              outcome: "success",
            }),
          ],
        }),
      }),
    );
    const user = userEvent.setup();
    page();
    const panel = await openMainDetail(user);
    const card = () => screen.getByRole("button", { name: /^Launched \d+$/ });
    // the run whose row has the focus: a Launched row's Details button, or (no launch in the detail) its tree item
    const focusedRun = () =>
      document.activeElement?.getAttribute("data-run-details") ??
      document.activeElement?.getAttribute("data-run-item");
    await user.click(within(panel).getByRole("button", { name: "Show in list" }));
    await waitFor(() => {
      expect(focusedRun()).toBe(MAIN);
    });
    // the viewer closes the card the reveal opened; the same run again opens it and focuses its row
    await user.click(card());
    expect(card()).toHaveAttribute("aria-expanded", "false");
    await user.click(
      within(screen.getByRole("region", { name: "Run details" })).getByRole("button", {
        name: "Show in list",
      }),
    );
    await waitFor(() => {
      expect(focusedRun()).toBe(MAIN);
    });
    expect(card()).toHaveAttribute("aria-expanded", "true");
    // closed again, then a sibling run's detail and its Show in list: open again, its row focused
    await user.click(card());
    expect(card()).toHaveAttribute("aria-expanded", "false");
    const tree = screen.getByRole("tree", { name: "Live agents" });
    const child = within(tree).getAllByRole("treeitem")[1] as HTMLElement;
    await user.click(within(child).getAllByRole("button", { name: "Run details" })[0] as HTMLElement);
    await user.click(
      await within(screen.getByRole("region", { name: "Run details" })).findByRole("button", {
        name: "Show in list",
      }),
    );
    await waitFor(() => {
      expect(focusedRun()).toBe(CHILD);
    });
    expect(card()).toHaveAttribute("aria-expanded", "true");
  });
});

/* --- the Launched groups --------------------------------------------------------------------------------------------- */

let n = 0;
function launch(overrides: Partial<LaunchItem>): LaunchItem {
  n += 1;
  const hex = n.toString(16).padStart(12, "0");
  return launchItem({
    launch_id: `1b2c3d4e-0000-4000-8000-${hex}`,
    run_id: `0a1b2c3d-1111-4000-8000-${hex}`,
    status: "ended",
    end_reason: "completed",
    outcome: "success",
    ...overrides,
  });
}
const at = (hoursAgo: number) => new Date(NOW - hoursAgo * 3600_000).toISOString();

describe("Launched: grouping", () => {
  it("live first, then pipelines (live ones first), then the ended one-offs by template; each launch once", () => {
    const live1 = launch({ status: "running", started_at: at(1) });
    const stopping = launch({ status: "stopping", started_at: at(2) });
    const oldPipe = [
      launch({ pipeline_id: PIPE, step: "implementer", started_at: at(50), ended_at: at(49) }),
    ];
    const livePipe = [
      launch({ pipeline_id: "9f8e7d6c-0000-4000-8000-0000000000b2", status: "running", started_at: at(3) }),
    ];
    const smoke = [launch({ started_at: at(5) }), launch({ started_at: at(6) })];
    const other = launch({ template_id: "implementer", started_at: at(4) });
    const noTemplate = launch({ template_id: null, started_at: at(7) });
    const groups = groupLaunches([...smoke, other, ...oldPipe, live1, noTemplate, stopping, ...livePipe]);
    expect(groups.live.map((l) => l.launch_id)).toEqual([live1.launch_id, stopping.launch_id]);
    expect(groups.pipelines.map((p) => p.id)).toEqual(["9f8e7d6c-0000-4000-8000-0000000000b2", PIPE]);
    expect(groups.pipelines[0]?.live).toBe(true);
    expect(groups.earlier.map((g) => [g.template, g.items.length])).toEqual([
      ["implementer", 1],
      ["smoke", 2],
      ["launch", 1],
    ]);
    expect(groups.earlierCount).toBe(4);
    const all = [
      ...groups.live,
      ...groups.pipelines.flatMap((p) => p.items),
      ...groups.earlier.flatMap((g) => g.items),
    ];
    expect(all).toHaveLength(8);
    expect(new Set(all.map((l) => l.launch_id)).size).toBe(8);
  });

  it("a pipeline is open by default while a step is live or for 24 h after its last step ended", () => {
    const ended = groupLaunches([
      launch({ pipeline_id: PIPE, ended_at: at(30) }),
      launch({ pipeline_id: PIPE, ended_at: at(23) }),
    ]).pipelines[0];
    if (ended === undefined) throw new Error("no pipeline");
    expect(ended.endedAt).toBe(NOW - 23 * 3600_000);
    expect(pipelineRecent(ended, NOW)).toBe(true);
    expect(pipelineRecent(ended, NOW + 3600_000)).toBe(false); // exactly 24 h later
    expect(pipelineRecent({ ...ended, endedAt: null }, NOW)).toBe(false);
    expect(pipelineRecent({ ...ended, live: true, endedAt: null }, NOW)).toBe(true);
    expect(PIPELINE_RECENT_MS).toBe(86_400_000);
    expect(pipelineSummary(ended)).toBe("2 steps");
    expect(
      pipelineSummary({ ...ended, items: [{ ...(ended.items[0] as LaunchItem), verdict: "pass" }] }),
    ).toBe("1 step · last verdict pass (agent's claim)");
  });

  function renderList(launches: LaunchItem[], opener?: (tab: string) => void) {
    const body = launchesBody({ launches });
    const list = (
      <NowContext value={NOW}>
        <PrivacyProvider level="off">
          <LaunchedList data={body} receivedAt={NOW} />
        </PrivacyProvider>
      </NowContext>
    );
    return renderApp(
      opener === undefined ? list : <OpenSettingsContext value={opener}>{list}</OpenSettingsContext>,
    );
  }
  const rowsOf = (scope: HTMLElement) =>
    within(scope)
      .queryAllByRole("row")
      .filter((r) => within(r).queryAllByRole("columnheader").length === 0);

  it("Earlier launches is folded at first; each template group shows its 5 newest, then Show more reveals the rest", async () => {
    const user = userEvent.setup();
    const smoke = Array.from({ length: 7 }, (_, i) => launch({ started_at: at(10 + i) }));
    renderList([launch({ status: "running", started_at: at(0.5) }), ...smoke]);
    expect(screen.getByRole("heading", { name: "Live now (1)" })).toBeInTheDocument();
    expect(rowsOf(document.body)).toHaveLength(1);
    const earlier = screen.getByRole("button", { name: "Earlier launches (7) smoke (7)" });
    expect(earlier).toHaveAttribute("aria-expanded", "false");
    await user.click(earlier);
    const group = screen.getByRole("button", { name: "smoke (7)" });
    expect(group).toHaveAttribute("aria-expanded", "true");
    expect(group.closest("h4")).not.toBeNull();
    expect(rowsOf(document.body)).toHaveLength(6); // live + the 5 newest
    expect(rowsOf(document.body)[1]).toHaveAttribute("data-launch", smoke[0]?.launch_id);
    await user.click(screen.getByRole("button", { name: "Show 2 more" }));
    expect(rowsOf(document.body)).toHaveLength(8);
    expect(screen.queryByRole("button", { name: /^Show \d+ more/ })).toBeNull();
    // remembered per viewer: the groups' state, by stable ids
    await user.click(group);
    expect(JSON.parse(globalThis.localStorage.getItem(LAUNCHED_KEY) ?? "{}")).toEqual({
      earlier: true,
      "template:smoke": false,
    });
  });

  it("says when the groups cover only the newest 50 launches", () => {
    renderList(Array.from({ length: 50 }, (_, i) => launch({ started_at: at(i + 1) })));
    expect(
      screen.getByRole("button", { name: /^Earlier launches \(50 of the newest 50\)/ }),
    ).toBeInTheDocument();
  });

  it("a folded pipeline shows its implementer's name from agents-live (masked per privacy), its steps and last verdict", async () => {
    const implementer = launch({
      pipeline_id: PIPE,
      step: "implementer",
      started_at: at(60),
      ended_at: at(59),
    });
    const review = launch({
      pipeline_id: PIPE,
      step: "second-reviewer",
      verdict: "pass",
      started_at: at(58),
    });
    server.use(
      ...agentsHandlers({ live: liveBody([run({ run_id: implementer.run_id, title: "Fix the login" })]) }),
    );
    const user = userEvent.setup();
    renderList([review, implementer]);
    const fold = await screen.findByRole("button", {
      name: "Fix the login 2 steps · last verdict pass (agent's claim)",
    });
    expect(fold).toHaveAttribute("aria-expanded", "false"); // ended more than 24 h ago
    await user.click(fold);
    expect(rowsOf(document.body).map((r) => r.getAttribute("data-launch"))).toEqual([
      review.launch_id,
      implementer.launch_id,
    ]);
  });

  it("a pipeline whose implementer agents-live does not know is named by its template and short id", () => {
    renderList([launch({ pipeline_id: PIPE, step: "implementer", template_id: "implementer" })]);
    expect(screen.getByRole("button", { name: /^implementer · 9f8e7d6c 1 step/ })).toBeInTheDocument();
  });

  it("a live pipeline is open whatever was remembered, and the viewer can still close it for now", async () => {
    globalThis.localStorage.setItem(LAUNCHED_KEY, `{"pipeline:${PIPE}":false}`);
    const user = userEvent.setup();
    renderList([launch({ pipeline_id: PIPE, status: "running", template_id: "implementer" })]);
    const fold = screen.getByRole("button", { name: /^implementer · 9f8e7d6c/ });
    expect(fold).toHaveAttribute("aria-expanded", "true");
    await user.click(fold);
    expect(fold).toHaveAttribute("aria-expanded", "false");
  });

  it("the unapproved line and the empty line open Settings → Launch & approvals where the shell offers it", async () => {
    const opened: string[] = [];
    const user = userEvent.setup();
    const body = launchesBody({ settings_approved: false });
    renderApp(
      <OpenSettingsContext value={(tab) => opened.push(tab)}>
        <LaunchedList data={body} receivedAt={NOW} />
      </OpenSettingsContext>,
    );
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(UNAPPROVED_LAUNCH_TEXT);
    await user.click(within(alert).getByRole("button", { name: "Settings → Launch & approvals" }));
    expect(screen.getByText(/No launched runs yet/)).toHaveTextContent(NO_LAUNCHES_TEXT);
    await user.click(
      within(screen.getByText(/No launched runs yet/)).getByRole("button", {
        name: "Settings → Launch & approvals",
      }),
    );
    expect(opened).toEqual(["launch", "launch"]);
  });

  it("without an opener the lines are plain words", () => {
    renderApp(<LaunchedList data={launchesBody({ settings_approved: false })} receivedAt={NOW} />);
    expect(screen.getByRole("alert")).toHaveTextContent(UNAPPROVED_LAUNCH_TEXT);
    expect(screen.queryByRole("button", { name: /Settings →/ })).toBeNull();
  });
});

/* --- the page's cards and jump row ---------------------------------------------------------------------------------- */

describe("the Agents page: cards and the jump row", () => {
  it("each card's header has its count; the jump row links to each (Launched only once it shows)", async () => {
    page();
    expect(await screen.findByRole("button", { name: "Needs you 1" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(await screen.findByRole("button", { name: "Running now 3" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(screen.getByRole("button", { name: "Older 1" })).toHaveAttribute("aria-expanded", "false");
    const jump = screen.getByRole("navigation", { name: "Agents page sections" });
    expect(
      within(jump)
        .getAllByRole("link")
        .map((a) => a.textContent),
    ).toEqual(["Needs you 1", "Running 3", "Older 1"]);
    expect(screen.queryByRole("button", { name: /^Launched/ })).toBeNull();
  });

  it("with launches, the Launched card and its link show their count", async () => {
    server.use(
      ...agentsHandlers({
        live,
        attention,
        launches: launchesBody({ launches: [launch({ started_at: at(1) }), launch({ started_at: at(2) })] }),
      }),
    );
    page();
    expect(await screen.findByRole("button", { name: "Launched 2" })).toBeInTheDocument();
    const jump = screen.getByRole("navigation", { name: "Agents page sections" });
    expect(within(jump).getByRole("link", { name: "Launched 2" })).toBeInTheDocument();
  });

  it("a jump opens a closed card and moves the focus to its heading; the hash never changes", async () => {
    const user = userEvent.setup();
    page();
    await screen.findByRole("button", { name: "Older 1" });
    const before = window.location.hash;
    await user.click(screen.getByRole("link", { name: "Older 1" }));
    expect(window.location.hash).toBe(before);
    const heading = screen.getByRole("heading", { level: 2, name: "Older 1" });
    expect(heading).toHaveFocus();
    expect(heading).toHaveAttribute("tabindex", "-1");
    expect(screen.getByRole("button", { name: "Older 1" })).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByRole("tree", { name: "Older idle agents" })).toBeInTheDocument();
  });

  it("a card folds, unmounts its content and is remembered per viewer", async () => {
    const user = userEvent.setup();
    const first = page();
    const toggle = await screen.findByRole("button", { name: "Running now 3" });
    expect(toggle).toHaveAttribute("aria-controls");
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).not.toHaveAttribute("aria-controls");
    expect(screen.queryByRole("tree", { name: "Live agents" })).toBeNull();
    expect(JSON.parse(globalThis.localStorage.getItem(CARDS_KEY) ?? "{}")).toEqual({ running: false });
    first.unmount();
    page();
    expect(await screen.findByRole("button", { name: "Running now 3" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });

  it("A4: a toast about an older run opens the Older card while the mark lasts", async () => {
    page();
    await screen.findByRole("button", { name: "Older 1" });
    act(() => {
      useAlertHighlight.getState().show([OLD]);
    });
    expect(screen.getByRole("button", { name: "Older 1" })).toHaveAttribute("aria-expanded", "true");
    act(() => {
      useAlertHighlight.getState().clear();
    });
    expect(screen.getByRole("button", { name: "Older 1" })).toHaveAttribute("aria-expanded", "false");
  });
});

describe("Settings deep links through the shell", () => {
  it("the Launched card's unapproved line opens Settings on Launch & approvals", async () => {
    server.use(
      ...agentsHandlers({
        live,
        attention,
        launches: launchesBody({ settings_approved: false, launches: [launch({ started_at: at(1) })] }),
      }),
    );
    const user = userEvent.setup();
    renderApp(<Shell />);
    const nav = screen.getByRole("navigation", { name: "Main" });
    await user.click(within(nav).getByRole("button", { name: /^Agents/ }));
    const alert = await screen.findByText(/not approved with Windows Hello/);
    await user.click(within(alert).getByRole("button", { name: "Settings → Launch & approvals" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
    const tab = screen.getByRole("tab", { name: "Launch & approvals" });
    expect(tab).toHaveAttribute("aria-selected", "true");
    expect(tab).toHaveFocus();
    expect(screen.getByRole("region", { name: "Security" })).toBeVisible();
  });
});
