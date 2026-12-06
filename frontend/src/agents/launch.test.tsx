import { createHash } from "node:crypto";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { LAUNCH_OPTIONS_KEY, LAUNCHES_KEY } from "@/api/agents";
import { ApiError } from "@/api/client";
import {
  PresenceError,
  setPresenceSigner,
  type PresenceErrorCode,
  type PresenceSigner,
} from "@/security/presenceSigner";
import { useSettings } from "@/settings";
import { LaunchSettings, NESTED_TEXT } from "@/shell/LaunchSettings";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import {
  AGENTS_BASE,
  agentsHandlers,
  LAUNCH_ID,
  LAUNCH_REPO,
  launchesBody,
  launchItem,
  NO_PIPELINE,
  runDetailBody,
  runDetailHandler,
  signedJson,
} from "@/test/agents";
import { server } from "@/test/server";
import { duration } from "@/widgets/agents-status/common";
import { NowContext } from "@/widgets/clock";
import { AgentsPage } from "./AgentsPage";
import { canResume, DOWN_TEXT, elapsedText, LaunchFacts, launchStatus, usd } from "./launch";
import {
  HELLO_MISMATCH_TEXT,
  HELLO_REFUSED_TEXT,
  HELLO_UNAVAILABLE_TEXT,
  helloProblem,
  launchProblem,
  NO_PRESENCE_TEXT,
} from "./LaunchDialog";
import { LAUNCH_PURPOSE, launchMessage } from "./launchMessage";

/** B1's signer interface with only `sign` doing anything (status and enrol are Settings → Security's). */
function signerWith(sign: PresenceSigner["sign"]): PresenceSigner {
  return {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign,
  };
}

beforeEach(() => {
  resetStores();
  mockApi();
});

afterEach(() => {
  setPresenceSigner(null);
});

/** Answers POST /api/agents/launch/<action> with `answer` (default ok) and records each body it was sent. */
function launchRoute(
  action: "prepare" | "commit" | "stop" | "settings",
  answer: (request: Request) => Promise<Response> | Response = (request) =>
    signedJson(request, { ok: true, launch_id: LAUNCH_ID, status: "stopping", run_id: null }),
): unknown[] {
  const bodies: unknown[] = [];
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/launch/${action}`, async ({ request }) => {
      bodies.push(JSON.parse(await request.clone().text()));
      return answer(request);
    }),
  );
  return bodies;
}

const refusal = (status: number, error: string, message: string) => (request: Request) =>
  signedJson(request, { detail: { error, message } }, status);

describe("the launch helpers", () => {
  it("names each status and end", () => {
    const base = { outcome: null, end_reason: null } as const;
    expect(launchStatus({ ...base, status: "running" })).toEqual({ text: "Running", tone: "ok" });
    expect(launchStatus({ ...base, status: "stopping" }).text).toBe("Stopping");
    expect(launchStatus({ status: "ended", end_reason: "completed", outcome: "success" }).text).toBe(
      "Finished",
    );
    expect(launchStatus({ status: "ended", end_reason: "completed", outcome: "fail" })).toEqual({
      text: "Failed",
      tone: "bad",
    });
    expect(launchStatus({ status: "ended", end_reason: "stopped", outcome: "cancelled" }).text).toBe(
      "Stopped by you",
    );
    expect(launchStatus({ status: "ended", end_reason: "limit", outcome: "cancelled" }).text).toBe(
      "Stopped at the time limit",
    );
    expect(launchStatus({ status: "ended", end_reason: "lost", outcome: "unknown" }).text).toBe("Lost");
    expect(launchStatus({ status: "ended", end_reason: "error", outcome: "fail" }).text).toBe(
      "Could not start",
    );
  });

  it("shows money and the elapsed time against the limit (ticking only while it runs)", () => {
    expect(usd(null)).toBe("—");
    expect(usd(0.004)).toBe("<$0.01");
    expect(usd(1.5)).toBe("$1.50");
    expect(elapsedText(launchItem({ elapsed_s: 600 }), 60)).toBe(`${duration(660)} of ${duration(7200)}`);
    expect(elapsedText(launchItem({ status: "ended", elapsed_s: 600 }), 60)).toBe(duration(600));
    expect(elapsedText(launchItem({ elapsed_s: 600 }), -5)).toBe(`${duration(600)} of ${duration(7200)}`);
  });

  it("reads a saved job's running row against its own limit, the launch cap only without one (5.3 E2b item 4)", () => {
    // the friction (2026-12-05): a 60-minute soak (its minutes plus 5) read "17s of 2h"; its own limit is 1h 5m
    const soak = launchItem({ elapsed_s: 17, kind: "script", job: { limit_s: 65 * 60 } });
    expect(elapsedText(soak, 0)).toBe(`${duration(17)} of ${duration(3900)}`);
    expect(elapsedText(soak, 0)).not.toContain(duration(7200));
    expect(elapsedText({ ...soak, job: { limit_s: null } }, 0)).toBe(`${duration(17)} of ${duration(7200)}`);
    expect(elapsedText({ ...soak, status: "ended" }, 0)).toBe(duration(17));
  });

  it("shows the launcher's own refusal sentence, and a fixed one for anything else", () => {
    expect(launchProblem(new ApiError(409, "At most 3 launched runs at once.", "limit reached"), "x")).toBe(
      "At most 3 launched runs at once.",
    );
    expect(launchProblem(new ApiError(503, "the collector is not running", "collector down"), "x")).toMatch(
      /collector is not running/,
    );
    expect(launchProblem(new ApiError(502, "<script>", "refused"), "fallback")).toBe("fallback");
    expect(launchProblem(new ApiError(200, "unverified", "unverified answer"), "fallback")).toBe("fallback");
    expect(launchProblem(new Error("boom"), "fallback")).toBe("fallback");
  });
});

describe("the presence message", () => {
  it("is launch_id NUL nonce NUL sha256(summary), all lowercase, under mc-launch-v1 (B1's Rust shape)", async () => {
    const message = await launchMessage(LAUNCH_ID, "c".repeat(32), "the summary");
    const hash = createHash("sha256").update("the summary").digest("hex");
    expect(new TextDecoder().decode(message)).toBe(`${LAUNCH_ID}\0${"c".repeat(32)}\0${hash}`);
    expect(new TextDecoder().decode(message)).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\0[0-9a-f]{32}\0[0-9a-f]{64}$/,
    );
    expect(LAUNCH_PURPOSE).toBe("mc-launch-v1");
  });

  it.each<[PresenceErrorCode | "other", string]>([
    ["cancelled", HELLO_REFUSED_TEXT],
    ["failed", HELLO_REFUSED_TEXT],
    ["mismatch", HELLO_MISMATCH_TEXT],
    ["not_supported", HELLO_UNAVAILABLE_TEXT],
    ["not_enrolled", HELLO_UNAVAILABLE_TEXT],
    ["other", HELLO_REFUSED_TEXT],
  ])("a signer error %s is said in words", (code, text) => {
    expect(helloProblem(code === "other" ? new Error("x") : new PresenceError(code))).toBe(text);
  });
});

/** s4-ui: opens the Launched card's "Earlier launches" group (folded at first). */
async function openEarlier(user: ReturnType<typeof userEvent.setup>, region: HTMLElement) {
  const toggle = within(region).getByRole("button", { name: /^Earlier launches/ });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  await user.click(toggle);
}

/** Every launch row of every group's table (their header rows left out). */
const bodyRows = (region: HTMLElement) =>
  within(region)
    .getAllByRole("row")
    .filter((row) => within(row).queryAllByRole("columnheader").length === 0);

describe("the Agents page: Launched", () => {
  const page = () => renderApp(<AgentsPage />);
  const section = () => screen.findByRole("region", { name: "Launched" });

  it("is hidden while there is no launch and no launch repo", async () => {
    page();
    await screen.findByRole("region", { name: "Running now" });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByRole("region", { name: "Launched" })).toBeNull();
  });

  it("lists each launch: status, template, elapsed against the limit, cost and denied calls", async () => {
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          running: 1,
          launches: [
            launchItem(),
            launchItem({
              launch_id: "1b2c3d4e-0000-4000-8000-0000000000a2",
              status: "ended",
              end_reason: "completed",
              outcome: "success",
              elapsed_s: 300,
              cost_usd: 0.05,
              denied: { Bash: 2, WebFetch: 1 },
            }),
          ],
        }),
      }),
    );
    const user = userEvent.setup();
    page();
    const region = await section();
    expect(within(region).getByText("1 of 3 running · each up to " + duration(7200))).toBeInTheDocument();
    // s4-ui: the running launch is under Live now; the finished one-off under Earlier launches, folded at first
    await openEarlier(user, region);
    const rows = bodyRows(region);
    expect(rows).toHaveLength(2);
    const [first, second] = rows as [HTMLElement, HTMLElement];
    expect(within(first).getByText("Running")).toBeInTheDocument();
    expect(first).toHaveTextContent("smoke");
    expect(first).toHaveTextContent("Orion");
    expect(first).toHaveTextContent("of " + duration(7200));
    expect(first).toHaveTextContent("$0.42");
    expect(within(first).getByRole("button", { name: "Stop smoke" })).toBeInTheDocument();
    expect(within(second).getByText("Finished")).toBeInTheDocument();
    expect(second).toHaveTextContent("3 tool calls denied: Bash ×2, WebFetch");
    expect(within(second).queryByRole("button", { name: /^Stop/ })).toBeNull();
  });

  it("hides the cost at privacy full", async () => {
    useSettings.setState({ privacy: "full" });
    server.use(...agentsHandlers({ launches: launchesBody({ running: 1, launches: [launchItem()] }) }));
    page();
    const region = await section();
    expect(region).not.toHaveTextContent("$0.42");
  });

  it("says nothing is enforced while the collector is down", async () => {
    server.use(
      ...agentsHandlers({
        launches: launchesBody({ collector: "down", running: 1, launches: [launchItem()] }),
      }),
    );
    page();
    expect(await within(await section()).findByText(DOWN_TEXT)).toBeInTheDocument();
  });

  it("Stop asks first: keeping it running sends nothing; stopping sends the launch id only", async () => {
    const bodies = launchRoute("stop");
    server.use(...agentsHandlers({ launches: launchesBody({ running: 1, launches: [launchItem()] }) }));
    const user = userEvent.setup();
    page();
    const region = await section();
    await user.click(within(region).getByRole("button", { name: "Stop smoke" }));
    let dialog = await screen.findByRole("dialog", { name: "Stop this run?" });
    await user.click(within(dialog).getByRole("button", { name: "Keep running" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(bodies).toEqual([]);
    await user.click(within(region).getByRole("button", { name: "Stop smoke" }));
    dialog = await screen.findByRole("dialog", { name: "Stop this run?" });
    await user.click(within(dialog).getByRole("button", { name: "Stop the run" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(bodies).toEqual([{ launch_id: LAUNCH_ID }]);
  });

  it("a Stop that fails keeps the dialog open with a fixed sentence", async () => {
    launchRoute("stop", refusal(409, "unknown launch", "That launch is not running."));
    server.use(...agentsHandlers({ launches: launchesBody({ running: 1, launches: [launchItem()] }) }));
    const user = userEvent.setup();
    page();
    await user.click(within(await section()).getByRole("button", { name: "Stop smoke" }));
    const dialog = await screen.findByRole("dialog", { name: "Stop this run?" });
    await user.click(within(dialog).getByRole("button", { name: "Stop the run" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("This launch has already ended.");
  });

  it("only an ended launch that finished or was stopped can be resumed", () => {
    expect(canResume(launchItem())).toBe(false);
    const ended = launchItem({ status: "ended", end_reason: "completed", outcome: "success" });
    expect(canResume(ended)).toBe(true);
    expect(canResume({ ...ended, end_reason: "stopped" })).toBe(true);
    expect(canResume({ ...ended, end_reason: "lost" })).toBe(false);
    expect(canResume({ ...ended, end_reason: "error" })).toBe(false);
    expect(canResume({ ...ended, repo: null })).toBe(false);
  });

  it("Resume prepares a resume of that launch (ids only) and goes through the same Hello step", async () => {
    const prepared = launchRoute("prepare", (request) =>
      signedJson(request, {
        ok: true,
        launch_id: "1b2c3d4e-0000-4000-8000-0000000000b1",
        nonce: "f".repeat(32),
        summary: "Template smoke\nResumes launch 1b2c3d4e",
        summary_sha256: "e".repeat(64),
        expires_in_s: 300,
        may_run_commands: false,
        presence: true,
      }),
    );
    const committed = launchRoute("commit", (request) =>
      signedJson(request, { ok: true, launch_id: LAUNCH_ID, status: "starting", run_id: null }),
    );
    setPresenceSigner(signerWith(() => Promise.resolve("c2ln")));
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          launches: [launchItem({ status: "ended", end_reason: "completed", outcome: "success" })],
        }),
      }),
    );
    const user = userEvent.setup();
    page();
    await openEarlier(user, await section());
    await user.click(within(await section()).getByRole("button", { name: "Resume smoke" }));
    const dialog = await screen.findByRole("dialog", { name: "Resume this run?" });
    expect(prepared).toEqual([
      {
        template_id: "smoke",
        repo: LAUNCH_REPO,
        model: "haiku",
        params: {},
        resume_from: LAUNCH_ID,
        privacy: "off",
      },
    ]);
    expect(committed).toEqual([]);
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(committed).toHaveLength(1);
    });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
  });

  it("a refused resume says why in the row", async () => {
    launchRoute("prepare", refusal(409, "cannot resume", "The earlier launch's worktree is gone."));
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          launches: [launchItem({ status: "ended", end_reason: "stopped", outcome: "cancelled" })],
        }),
      }),
    );
    const user = userEvent.setup();
    page();
    const region = await section();
    await openEarlier(user, region);
    await user.click(within(region).getByRole("button", { name: "Resume smoke" }));
    expect(await within(region).findByRole("alert")).toHaveTextContent(
      "The earlier launch's worktree is gone.",
    );
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("b9b F6: a poll that drops or moves the row never unmounts its open Resume or Stop dialog", async () => {
    launchRoute("prepare", (request) =>
      signedJson(request, {
        ok: true,
        launch_id: "1b2c3d4e-0000-4000-8000-0000000000b1",
        nonce: "f".repeat(32),
        summary: "Template smoke\nResumes launch 1b2c3d4e",
        summary_sha256: "e".repeat(64),
        expires_in_s: 300,
        may_run_commands: false,
        presence: true,
      }),
    );
    setPresenceSigner(signerWith(() => Promise.resolve("c2ln")));
    const answers = {
      launches: launchesBody({
        launches: [launchItem({ status: "ended", end_reason: "completed", outcome: "success" })],
      }),
    };
    server.use(...agentsHandlers(answers));
    const user = userEvent.setup();
    const { data } = page();
    await openEarlier(user, await section());
    await user.click(within(await section()).getByRole("button", { name: "Resume smoke" }));
    await screen.findByRole("dialog", { name: "Resume this run?" });
    // the next answer no longer has the row (another launch keeps the section on the page)
    answers.launches = launchesBody({
      launches: [
        launchItem({
          launch_id: "1b2c3d4e-0000-4000-8000-0000000000c9",
          template_id: "other",
          status: "ended",
          end_reason: "error",
          outcome: "failure",
        }),
      ],
    });
    await data.queryClient.refetchQueries({ queryKey: [LAUNCHES_KEY] });
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "Resume smoke" })).toBeNull();
    });
    expect(screen.getByRole("dialog", { name: "Resume this run?" })).toBeInTheDocument();

    // a running row's Stop: the next answer moves it from Live now to its pipeline group
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));
    answers.launches = launchesBody({ running: 1, launches: [launchItem()] });
    await data.queryClient.refetchQueries({ queryKey: [LAUNCHES_KEY] });
    await user.click(await within(await section()).findByRole("button", { name: "Stop smoke" }));
    await screen.findByRole("dialog", { name: "Stop this run?" });
    answers.launches = launchesBody({
      launches: [launchItem({ status: "ended", end_reason: "completed", outcome: "success" })],
    });
    await data.queryClient.refetchQueries({ queryKey: [LAUNCHES_KEY] });
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "Stop smoke" })).toBeNull();
    });
    expect(screen.getByRole("dialog", { name: "Stop this run?" })).toBeInTheDocument();
  });

  it("b9b F7: after a Stop, the focus goes to the row's Details button, never to <body>", async () => {
    const answers = { launches: launchesBody({ running: 1, launches: [launchItem()] }) };
    launchRoute("stop", (request) => {
      answers.launches = launchesBody({ running: 1, launches: [launchItem({ status: "stopping" })] });
      return signedJson(request, { ok: true, launch_id: LAUNCH_ID, status: "stopping", run_id: null });
    });
    server.use(...agentsHandlers(answers));
    const user = userEvent.setup();
    page();
    await user.click(within(await section()).getByRole("button", { name: "Stop smoke" }));
    const dialog = await screen.findByRole("dialog", { name: "Stop this run?" });
    await user.click(within(dialog).getByRole("button", { name: "Stop the run" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Details of smoke" })).toHaveFocus();
    });
  });

  it("b9b review R10: after a Resume starts and its row loses the button, the focus goes to the row, not <body>", async () => {
    launchRoute("prepare", (request) =>
      signedJson(request, {
        ok: true,
        launch_id: "1b2c3d4e-0000-4000-8000-0000000000b1",
        nonce: "f".repeat(32),
        summary: "Template smoke\nResumes launch 1b2c3d4e",
        summary_sha256: "e".repeat(64),
        expires_in_s: 300,
        may_run_commands: false,
        presence: true,
      }),
    );
    const answers = {
      launches: launchesBody({
        launches: [launchItem({ status: "ended", end_reason: "completed", outcome: "success" })],
      }),
    };
    launchRoute("commit", (request) => {
      // the row stays where it is but loses its Resume button (whether that answer is on the page when the dialog
      // closes is a race; after the action the focus goes to the row either way)
      answers.launches = launchesBody({
        launches: [launchItem({ status: "ended", end_reason: "lost", outcome: "success" })],
      });
      return signedJson(request, { ok: true, launch_id: LAUNCH_ID, status: "starting", run_id: null });
    });
    setPresenceSigner(signerWith(() => Promise.resolve("c2ln")));
    server.use(...agentsHandlers(answers));
    const user = userEvent.setup();
    page();
    await openEarlier(user, await section());
    await user.click(within(await section()).getByRole("button", { name: "Resume smoke" }));
    const dialog = await screen.findByRole("dialog", { name: "Resume this run?" });
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Details of smoke" })).toHaveFocus();
    });
  });

  it("Details opens the launched run's detail", async () => {
    const seen: string[] = [];
    server.use(
      ...agentsHandlers({ launches: launchesBody({ running: 1, launches: [launchItem()] }) }),
      runDetailHandler(() => runDetailBody(), seen),
    );
    const user = userEvent.setup();
    page();
    await user.click(within(await section()).getByRole("button", { name: "Details of smoke" }));
    expect(await screen.findByRole("region", { name: "Run details" })).toBeInTheDocument();
    await waitFor(() => {
      expect(seen.length).toBeGreaterThan(0);
    });
  });
});

describe("the run detail's launch facts", () => {
  const launch = {
    launch_id: LAUNCH_ID,
    template_id: "smoke",
    template_version: "a".repeat(64),
    launched_at: "2026-11-16T11:50:00.000Z",
    ended_at: "2026-11-16T11:51:00.000Z",
    status: "ended" as const,
    stop_by: null,
    outcome: "success",
    end_reason: "completed" as const,
    num_turns: 2,
    total_cost_usd: 0.0123,
    duration_ms: 61_000,
    is_error: false,
    subtype: "success",
    denied: { Bash: 1 },
    report_path: "mc-smoke-1b2c3d4e.txt",
    report_exists: true,
    base_commit: "b".repeat(40),
    permission_mode: "acceptEdits",
    max_turns: 3,
    may_run_commands: false,
    resumed_from_launch: null,
    fix_round: 0,
    brief_path: null,
    slot: null,
    ...NO_PIPELINE,
  };

  it("shows nothing for a run Mission Control did not launch", () => {
    const { container } = render(<LaunchFacts launch={null} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("shows the template, the outcome numbers, the denied calls and the report", () => {
    render(
      <NowContext value={Date.parse("2026-11-16T12:00:00Z")}>
        <LaunchFacts launch={launch} />
      </NowContext>,
    );
    const region = screen.getByRole("region", { name: "Launched by Mission Control" });
    expect(region).toHaveTextContent("smoke");
    expect(region).toHaveTextContent("Finished");
    expect(region).toHaveTextContent("$0.01");
    expect(region).toHaveTextContent("1 tool call denied: Bash");
    expect(region).toHaveTextContent("no command tools");
    expect(region).toHaveTextContent("mc-smoke-1b2c3d4e.txt (written)");
    expect(region).toHaveTextContent("bbbbbbbbbbbb");
  });

  it("names the launch by its own id, and a resume by the launch it resumed (display fix round)", () => {
    const earlier = "9f8e7d6c-0000-4000-8000-0000000000b2";
    render(
      <NowContext value={Date.parse("2026-11-16T12:00:00Z")}>
        <LaunchFacts launch={{ ...launch, resumed_from_launch: earlier }} />
      </NowContext>,
    );
    const region = screen.getByRole("region", { name: "Launched by Mission Control" });
    expect(within(region).getByTitle(LAUNCH_ID)).toHaveTextContent(/^1b2c3d4e$/);
    expect(region).toHaveTextContent("resumed launch 9f8e7d6c");
  });
});

describe("Settings → Launch", () => {
  const withRepo = launchesBody({
    settings: { status: "file", repos: [{ id: LAUNCH_REPO, name: "Orion", path: "C:\\work\\orion" }] },
  });
  /** The card once the launches answer is in (the card itself shows while it is read). */
  const card = async () => {
    const region = await screen.findByRole("region", { name: "Launch" });
    await within(region).findByRole("button", { name: "Save limits" });
    return region;
  };

  it("saves the limits in seconds, and refuses values outside the bounds before sending", async () => {
    const bodies = launchRoute("settings", (request) => signedJson(request, { ok: true }));
    server.use(...agentsHandlers({ launches: withRepo }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    const region = await card();
    const runs = within(region).getByLabelText(/Runs at once/);
    const minutes = within(region).getByLabelText(/Minutes per run/);
    const cost = within(region).getByLabelText(/Cost alert above/);
    expect(runs).toHaveValue("3");
    expect(minutes).toHaveValue("120");
    expect(cost).toHaveValue("30");
    await user.clear(runs);
    await user.type(runs, "9");
    expect(runs).toHaveAttribute("aria-invalid", "true");
    expect(within(region).getByRole("button", { name: "Save limits" })).toBeDisabled();
    await user.clear(runs);
    await user.type(runs, "2");
    await user.clear(minutes);
    await user.type(minutes, "9");
    expect(minutes).toHaveAttribute("aria-invalid", "true"); // under 10 minutes
    await user.clear(minutes);
    await user.type(minutes, "90");
    await user.clear(cost);
    await user.type(cost, "12.5");
    await user.click(within(region).getByRole("button", { name: "Save limits" }));
    await waitFor(() => {
      expect(bodies).toEqual([{ limits: { max_runs: 2, wall_s: 5400, cost_per_hour: 12.5 } }]);
    });
    expect(await within(region).findByText("Limits saved.")).toBeInTheDocument();
  });

  it("B9a: saved limits reset the fields (from here or elsewhere) and keep 'Limits saved.'; each repo row is its own", async () => {
    const two = (maxRuns: number) =>
      launchesBody({
        settings: {
          status: "file",
          max_runs: maxRuns,
          repos: [
            { id: LAUNCH_REPO, name: "Orion", path: "C:\\work\\orion" },
            { id: "h:0b1c2d3e4f5a6b7c", name: "Vega", path: "C:\\work\\vega" },
          ],
        },
      });
    let current = two(3);
    launchRoute("settings", (request) => signedJson(request, { ok: true }));
    server.use(
      ...agentsHandlers({
        get launches() {
          return current;
        },
      }),
    );
    const user = userEvent.setup();
    renderApp(<LaunchSettings />); // two repos: duplicate keys would log a React error (the F1 guard fails the test)
    const region = await card();
    const runs = within(region).getByLabelText(/Runs at once/);
    // each row keeps its own name field
    await user.type(within(region).getByLabelText("Name of Vega"), "2");
    expect(within(region).getByLabelText("Name of Vega")).toHaveValue("Vega2");
    expect(within(region).getByLabelText("Name of Orion")).toHaveValue("Orion");
    // saved here: the collector stores 2, the fields show it, and the message stays (no remount)
    await user.clear(runs);
    await user.type(runs, "2");
    current = two(2);
    await user.click(within(region).getByRole("button", { name: "Save limits" }));
    expect(await within(region).findByText("Limits saved.")).toBeInTheDocument();
    expect(within(region).getByLabelText(/Runs at once/)).toHaveValue("2");
    // typed but not saved, then saved elsewhere (the next answer says 5): the field shows what is stored
    await user.clear(runs);
    await user.type(runs, "4");
    current = two(5);
    await user.click(within(region).getByRole("button", { name: "Save ref" })); // any save reads the list again
    await waitFor(() => {
      expect(within(region).getByLabelText(/Runs at once/)).toHaveValue("5");
    });
    expect(within(region).getByLabelText("Name of Vega")).toHaveValue("Vega2"); // the rows are not remounted
  });

  it("B9a fix round L2: an answer with the same limits keeps what is typed; a changed wall_s alone resets the minutes", async () => {
    const limits = (wallS: number) =>
      launchesBody({ settings: { status: "file", max_runs: 3, wall_s: wallS, repos: [] } });
    let current = limits(1800);
    let reads = 0;
    launchRoute("settings", (request) => signedJson(request, { ok: true }));
    server.use(
      ...agentsHandlers({
        get launches() {
          reads += 1;
          return current;
        },
      }),
    );
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    const region = await card();
    const minutes = within(region).getByLabelText(/Minutes per run/);
    expect(minutes).toHaveValue("30");
    // typed, then a refetch with identical values (any save reads the list again): the typed value stays
    await user.clear(minutes);
    await user.type(minutes, "45");
    current = limits(1800);
    const before = reads;
    await user.click(within(region).getByRole("button", { name: "Save ref" }));
    await waitFor(() => {
      expect(reads).toBeGreaterThan(before); // the identical answer was read and rendered
    });
    await screen.findByText(/saved/i);
    expect(within(region).getByLabelText(/Minutes per run/)).toHaveValue("45");
    // only wall_s changes elsewhere (to 60 min): the minutes field shows what is stored
    current = limits(3600);
    await user.click(within(region).getByRole("button", { name: "Save ref" }));
    await waitFor(() => {
      expect(within(region).getByLabelText(/Minutes per run/)).toHaveValue("60");
    });
    expect(within(region).getByLabelText(/Runs at once/)).toHaveValue("3");
  });

  it("saves the template ref, and an empty one as null", async () => {
    // b9b F3: the answer echoes the saved ref (a key on it remounted the form, which dropped "Template ref saved.")
    let saved: string | null = null;
    const bodies = launchRoute("settings", async (request) => {
      const body = (await request.clone().json()) as { template_ref?: string | null };
      if ("template_ref" in body) saved = body.template_ref ?? null;
      return signedJson(request, { ok: true });
    });
    server.use(
      ...agentsHandlers({
        get launches() {
          return launchesBody({
            settings: {
              status: "file",
              template_ref: saved,
              repos: [{ id: LAUNCH_REPO, name: "Orion", path: "C:\\work\\orion" }],
            },
          });
        },
      }),
    );
    const user = userEvent.setup();
    const { data } = renderApp(<LaunchSettings />);
    const optionsKey = [LAUNCH_OPTIONS_KEY, LAUNCH_REPO, "off"];
    data.queryClient.setQueryData(optionsKey, { templates: [] }); // the dialog's options at the old ref
    const region = await card();
    const block = within(region).getByRole("form", { name: "Templates" }); // its own heading, like the other blocks
    expect(within(block).getByLabelText(/git ref/)).toBeInTheDocument();
    await user.type(within(region).getByLabelText(/git ref/), "v2-frontend");
    await user.click(within(region).getByRole("button", { name: "Save ref" }));
    await waitFor(() => {
      expect(bodies).toEqual([{ template_ref: "v2-frontend" }]);
    });
    expect(await within(region).findByText("Template ref saved.")).toBeInTheDocument();
    expect(within(region).getByLabelText(/git ref/)).toHaveValue("v2-frontend");
    expect(data.queryClient.getQueryState(optionsKey)?.isInvalidated).toBe(true); // b9b F4: read again at next open
    await user.clear(within(region).getByLabelText(/git ref/));
    await user.click(within(region).getByRole("button", { name: "Save ref" }));
    await waitFor(() => {
      expect(bodies).toEqual([{ template_ref: "v2-frontend" }, { template_ref: null }]);
    });
  });

  it("adds, renames and (after a second click) removes a launch repo; a refusal shows the launcher's sentence", async () => {
    const bodies = launchRoute("settings", (request) => signedJson(request, { ok: true }));
    server.use(...agentsHandlers({ launches: withRepo }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    const region = await card();
    expect(within(region).getByText("C:\\work\\orion")).toBeInTheDocument();
    const add = within(region).getByRole("button", { name: "Add repo" });
    expect(add).toBeDisabled();
    await user.type(within(region).getByLabelText(/Folder/), "C:\\work\\vega");
    await user.type(within(region).getByLabelText(/^Name$/), "Vega");
    await user.click(add);
    await waitFor(() => {
      expect(bodies).toEqual([{ repo_add: { path: "C:\\work\\vega", name: "Vega" } }]);
    });
    const name = within(region).getByLabelText("Name of Orion");
    await user.clear(name);
    await user.type(name, "Orion2");
    await user.click(within(region).getByRole("button", { name: "Rename" }));
    await waitFor(() => {
      expect(bodies).toHaveLength(2);
    });
    expect(bodies[1]).toEqual({ repo_rename: { id: LAUNCH_REPO, name: "Orion2" } });
    expect(await within(region).findByText("Renamed.")).toBeInTheDocument();
    await user.click(within(region).getByRole("button", { name: "Remove Orion" }));
    expect(bodies).toHaveLength(2);
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/launch/settings`, async ({ request }) => {
        bodies.push(JSON.parse(await request.clone().text()));
        return refusal(400, "unknown repo", "That launch repo is not listed.")(request);
      }),
    );
    await user.click(within(region).getByRole("button", { name: "Confirm remove" }));
    expect(await within(region).findByRole("alert")).toHaveTextContent("That launch repo is not listed.");
    expect(bodies[2]).toEqual({ repo_remove: { id: LAUNCH_REPO } });
  });

  it("says when launched runs can't leave the collector's job", async () => {
    server.use(...agentsHandlers({ launches: { ...withRepo, breakaway: "not allowed" } }));
    renderApp(<LaunchSettings />);
    expect(within(await card()).getByText(NESTED_TEXT)).toBeInTheDocument();
  });

  it("hides the repos and the smoke test at privacy semi", async () => {
    useSettings.setState({ privacy: "semi" });
    server.use(...agentsHandlers({ launches: withRepo }));
    renderApp(<LaunchSettings />);
    const region = await card();
    expect(within(region).getByText(/Turn privacy off/)).toBeInTheDocument();
    expect(within(region).queryByRole("button", { name: "Launch smoke test" })).toBeNull();
    expect(region).not.toHaveTextContent("orion");
  });

  const PREPARED = {
    ok: true,
    launch_id: LAUNCH_ID,
    nonce: "d".repeat(32),
    summary: "Template smoke (version aaaaaaaaaaaa)\nRepo Orion at bbbbbbbbbbbb\nModel haiku",
    summary_sha256: "e".repeat(64),
    expires_in_s: 300,
    may_run_commands: false,
    presence: true,
  };

  it("the smoke test: prepare, show the summary, sign it with Hello, commit with the signature", async () => {
    const prepared = launchRoute("prepare", (request) => signedJson(request, PREPARED));
    const committed = launchRoute("commit", (request) =>
      signedJson(request, { ok: true, launch_id: LAUNCH_ID, status: "starting", run_id: null }),
    );
    const signed: { purpose: string; message: string }[] = [];
    setPresenceSigner(
      signerWith((purpose, message) => {
        signed.push({ purpose, message: new TextDecoder().decode(message) });
        return Promise.resolve("c2lnbmF0dXJl");
      }),
    );
    server.use(...agentsHandlers({ launches: withRepo }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    await user.click(within(await card()).getByRole("button", { name: "Launch smoke test" }));
    const dialog = await screen.findByRole("dialog", { name: "Launch the smoke test?" });
    expect(prepared).toEqual([
      { template_id: "smoke", repo: LAUNCH_REPO, model: "haiku", params: {}, privacy: "off" },
    ]);
    expect(dialog).toHaveTextContent("Repo Orion at bbbbbbbbbbbb");
    expect(committed).toEqual([]); // nothing starts before Hello
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(committed).toEqual([{ launch_id: LAUNCH_ID, nonce: "d".repeat(32), signature: "c2lnbmF0dXJl" }]);
    });
    const hash = createHash("sha256").update(PREPARED.summary).digest("hex");
    expect(signed).toEqual([
      { purpose: "mc-launch-v1", message: `${LAUNCH_ID}\0${"d".repeat(32)}\0${hash}` },
    ]);
    expect(await screen.findByText(/Started\. It shows on the Agents page/)).toBeInTheDocument();
  });

  it("a Hello refusal starts nothing; a run that may run commands says so", async () => {
    launchRoute("prepare", (request) => signedJson(request, { ...PREPARED, may_run_commands: true }));
    const committed = launchRoute("commit");
    setPresenceSigner(signerWith(() => Promise.reject(new PresenceError("cancelled"))));
    server.use(...agentsHandlers({ launches: withRepo }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    await user.click(within(await card()).getByRole("button", { name: "Launch smoke test" }));
    const dialog = await screen.findByRole("dialog", { name: "Launch the smoke test?" });
    expect(dialog).toHaveTextContent("May run commands: yes");
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(HELLO_REFUSED_TEXT);
    expect(committed).toEqual([]);
  });

  it("without a presence verifier the summary shows but Approve is off", async () => {
    launchRoute("prepare", (request) => signedJson(request, { ...PREPARED, presence: false }));
    server.use(...agentsHandlers({ launches: { ...withRepo, presence: false } }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    await user.click(within(await card()).getByRole("button", { name: "Launch smoke test" }));
    const dialog = await screen.findByRole("dialog", { name: "Launch the smoke test?" });
    expect(dialog).toHaveTextContent(NO_PRESENCE_TEXT);
    expect(within(dialog).getByRole("button", { name: "Approve with Windows Hello" })).toBeDisabled();
  });

  it("a refused prepare shows the launcher's sentence and opens no dialog", async () => {
    launchRoute("prepare", refusal(409, "limit reached", "At most 3 launched runs at once."));
    server.use(...agentsHandlers({ launches: withRepo }));
    const user = userEvent.setup();
    renderApp(<LaunchSettings />);
    const region = await card();
    await user.click(within(region).getByRole("button", { name: "Launch smoke test" }));
    expect(await within(region).findByRole("alert")).toHaveTextContent("At most 3 launched runs at once.");
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});
