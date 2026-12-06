import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { recordingOpener, setSessionOpener, useSessionSupport, type SessionLog } from "@/agents/session";
import { HIGHLIGHT_MS, useAlertHighlight } from "@/alerts/highlight";
import { countdown } from "@/lib/format";
import { REQUESTS_NOTE } from "@/agents/LaunchRequests";
import {
  AGENTS_BASE,
  agentsHandlers,
  attentionBody,
  attentionItem,
  b4AttentionBody,
  launchesBody,
  launchRequest,
  REQUEST_ID,
  signedJson,
  stuckItem,
  yourTurnItem,
} from "@/test/agents";
import { server } from "@/test/server";
import { PANEL_MATRIX, privateLeaks, renderWidget } from "../test-utils";
import {
  ALL_CLEAR_TEXT,
  countText,
  FAILED_SEEN_TITLE,
  GONE_TEXT,
  REQUESTS_COMPACT_BELOW_W,
  SECTIONS,
  seenProblem,
  stuckText,
  workEndedText,
} from "./AgentsAttention";
import { yourTurnItemSchema } from "@/api/agents";
import { ApiError } from "@/api/client";
import def from "./index";

const PROJECTS = ["Lyra-Secret-Client", "Vega-Private-Repo"];
const body = attentionBody([
  attentionItem({ run_id: "old", project: PROJECTS[0] ?? null, seconds: 1800, reason: "waiting_approval" }),
  attentionItem({
    run_id: "mid",
    project: PROJECTS[1] ?? null,
    seconds: 600,
    reason: "waiting_input",
    waiting_for: "input",
  }),
  attentionItem({
    run_id: "new",
    project: null,
    seconds: 30,
    reason: "failed",
    waiting_for: null,
    kind: "antigravity",
  }),
]);
const rows = () =>
  within(screen.getByRole("list", { name: "Needs attention, oldest first" })).getAllByRole("listitem");

describe("agents-attention: Panel states Ã— privacy levels", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    renderWidget(
      def,
      { state, data: body, error: state === "unavailable" ? "unreachable" : undefined },
      privacy,
    );
    const panel = screen.getByRole("region", { name: "Needs attention" });
    if (state === "loading") {
      expect(panel).toHaveAttribute("aria-busy", "true");
      return;
    }
    if (state === "unavailable") {
      expect(screen.queryByRole("list", { name: /Needs attention/ })).not.toBeInTheDocument();
      return;
    }
    expect(rows()).toHaveLength(3);
    expect(within(panel).getByText("3 need you")).toBeInTheDocument();
    if (privacy === "off") for (const p of PROJECTS) expect(screen.getByText(p)).toBeInTheDocument();
    else expect(privateLeaks(PROJECTS)).toEqual([]);
  });
});

describe("agents-attention: the list", () => {
  it("keeps the server's order (oldest first) with a reason, a pill and the time waiting", () => {
    renderWidget(def, { state: "ok", data: body });
    const [first, second, third] = rows();
    expect(first).toHaveTextContent(`Needs approval${countdown(1800)}`);
    expect(second).toHaveTextContent(`Needs input${countdown(600)}`);
    expect(third).toHaveTextContent(`Failed${countdown(30)}`);
    expect(first).not.toHaveTextContent("Waiting for you"); // the reason is the pill
    expect(within(third as HTMLElement).getByRole("img", { name: "Antigravity" })).toBeInTheDocument();
    expect(third).toHaveTextContent("No project");
  });

  it("an empty list is one calm line in the body, and the header does not say it again (A3c)", () => {
    renderWidget(def, { state: "ok", data: attentionBody([]) });
    const panel = screen.getByRole("region", { name: "Needs attention" });
    expect(within(panel).getByText(ALL_CLEAR_TEXT)).toBeInTheDocument();
    expect(ALL_CLEAR_TEXT).toBe("All clear: nothing needs you");
    expect(within(panel).getAllByText(/all clear/i)).toHaveLength(1); // said once: the body, not the header too
    expect(within(panel).queryByText(/^\d+ needs? you$/)).not.toBeInTheDocument();
    expect(within(panel).queryByRole("list")).not.toBeInTheDocument();
  });

  it("the header counts again as soon as something waits", () => {
    renderWidget(def, { state: "ok", data: attentionBody([attentionItem({})]) });
    const panel = screen.getByRole("region", { name: "Needs attention" });
    expect(within(panel).getByText("1 needs you")).toBeInTheDocument();
    expect(within(panel).queryByText(ALL_CLEAR_TEXT)).not.toBeInTheDocument();
  });

  it("a server-masked project is a bar even at privacy off", () => {
    renderWidget(def, {
      state: "ok",
      data: attentionBody([attentionItem({ project: null, project_masked: true })]),
    });
    expect(within(rows()[0] as HTMLElement).getByRole("img", { name: "hidden" })).toBeInTheDocument();
  });
});

describe("agents-attention: the run a clicked notification was about (A4)", () => {
  afterEach(() => {
    act(() => {
      useAlertHighlight.getState().clear();
    });
    vi.useRealTimers();
  });

  it("marks the clicked run's row; the others stay plain", () => {
    act(() => {
      useAlertHighlight.getState().show(["mid"]);
    });
    renderWidget(def, { state: "ok", data: body });
    const [first, second, third] = rows();
    expect(second).toHaveAttribute("aria-current", "true");
    expect(first).not.toHaveAttribute("aria-current");
    expect(third).not.toHaveAttribute("aria-current");
    expect(screen.queryByText(GONE_TEXT)).not.toBeInTheDocument();
  });

  it("says 'no longer waiting' when none of the clicked runs is on the list any more", () => {
    act(() => {
      useAlertHighlight.getState().show(["answered-meanwhile"]);
    });
    renderWidget(def, { state: "ok", data: body });
    expect(screen.getByRole("status")).toHaveTextContent(GONE_TEXT);
    for (const row of rows()) expect(row).not.toHaveAttribute("aria-current");
  });

  it("the mark clears itself after a while, so a later visit is plain", () => {
    vi.useFakeTimers();
    act(() => {
      useAlertHighlight.getState().show(["mid"]);
    });
    renderWidget(def, { state: "ok", data: body });
    expect(rows()[1]).toHaveAttribute("aria-current", "true");
    act(() => {
      vi.advanceTimersByTime(HIGHLIGHT_MS);
    });
    expect(rows()[1]).not.toHaveAttribute("aria-current");
  });
});

/* --- B4: "your turn" and "may be stuck" ------------------------------------------------------------------------------ */

const b4 = b4AttentionBody(
  [attentionItem({ run_id: "wait", project: "Vega" })],
  [
    yourTurnItem({
      run_id: "11111111-1111-4111-8111-111111111111",
      project: "Lyra-Secret-Client",
      seconds: 60,
    }),
    yourTurnItem({
      run_id: "22222222-2222-4222-8222-222222222222",
      project: "Antigravity-Repo",
      kind: "antigravity",
      approximate: true,
      seconds: 600,
      actions: [],
    }),
  ],
  [
    stuckItem({ run_id: "s-1", project: "Orion", rule: "no_activity", seconds: 900, count: 900 }),
    stuckItem({ run_id: "s-2", project: null, rule: "tool_failures", count: 5, tool: "Bash", seconds: 90 }),
  ],
);
const turnRows = () =>
  within(screen.getByRole("list", { name: "Your turn, newest first" })).getAllByRole("listitem");
const stuckRows = () =>
  within(screen.getByRole("list", { name: "May be stuck, longest first" })).getAllByRole("listitem");

describe("agents-attention: B4 sections", () => {
  it("shows Needs you, then May be stuck, then Your turn, each with its heading, in the server's order", () => {
    renderWidget(def, { state: "ok", data: b4 });
    const headings = screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
    expect(headings).toEqual([SECTIONS.needs, SECTIONS.stuck, SECTIONS.turn]);
    expect(rows()).toHaveLength(1);
    expect(stuckRows()[0]).toHaveTextContent("No activity for 15 min");
    expect(stuckRows()[1]).toHaveTextContent("Bash failed 5 times in a row");
    expect(turnRows()[0]).toHaveTextContent("Lyra-Secret-Client");
    expect(turnRows()[0]).toHaveTextContent("Finished");
    expect(turnRows()[1]).toHaveTextContent("approximate");
    // the sections are blocks, not landmarks: the panel stays the only region
    expect(screen.getAllByRole("region")).toHaveLength(1);
    expect(
      within(screen.getByRole("region", { name: "Needs attention" })).getByText("3 need you"),
    ).toBeInTheDocument();
  });

  it("a section with nothing in it is left out; nothing at all is the one all-clear line", () => {
    renderWidget(def, { state: "ok", data: b4AttentionBody([], [yourTurnItem()], []) });
    expect(screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent)).toEqual([SECTIONS.turn]);
    expect(screen.queryByRole("list", { name: "Needs attention, oldest first" })).not.toBeInTheDocument();
  });

  it.each(["semi", "full"] as const)("names nothing private at privacy %s", (privacy) => {
    renderWidget(def, { state: "ok", data: b4 }, privacy);
    expect(privateLeaks(["Lyra-Secret-Client", "Antigravity-Repo", "Orion", "Vega"])).toEqual([]);
  });

  it("only a row with a mark-seen action has Seen", () => {
    renderWidget(def, { state: "ok", data: b4 });
    expect(within(turnRows()[0] as HTMLElement).getByRole("button", { name: "Seen" })).toBeInTheDocument();
    expect(
      within(turnRows()[1] as HTMLElement).queryByRole("button", { name: "Seen" }),
    ).not.toBeInTheDocument();
    for (const row of stuckRows())
      expect(within(row).queryByRole("button", { name: "Seen" })).not.toBeInTheDocument();
  });

  it.each(["off", "semi"] as const)(
    "each Seen is described by its own row's names, masked at privacy %s",
    (privacy) => {
      const two = b4AttentionBody(
        [],
        [
          yourTurnItem({ run_id: "11111111-1111-4111-8111-111111111111", project: "Lyra-Secret-Client" }),
          yourTurnItem({ run_id: "33333333-3333-4333-8333-333333333333", project: "Orion" }),
        ],
        [],
      );
      renderWidget(def, { state: "ok", data: two }, privacy);
      const [first, second] = turnRows().map((row) => within(row).getByRole("button", { name: "Seen" }));
      if (privacy === "off") {
        expect(first).toHaveAccessibleDescription(/Lyra-Secret-Client/);
        expect(second).toHaveAccessibleDescription(/Orion/);
      } else {
        expect(first).toHaveAccessibleDescription(/^Finished/); // the names are bars there, as on screen
        expect(first?.getAttribute("aria-describedby")).not.toBe(second?.getAttribute("aria-describedby"));
        expect(privateLeaks(["Lyra-Secret-Client", "Orion"])).toEqual([]);
      }
    },
  );

  it("Seen hides the row at once and sends the run and the turn end it marks", async () => {
    const bodies: unknown[] = [];
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
        bodies.push(await request.clone().json());
        return signedJson(request, { ok: true, titles: false, labels: 0, hidden: 0, purged: 0 });
      }),
    );
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: b4 });
    await user.click(within(turnRows()[0] as HTMLElement).getByRole("button", { name: "Seen" }));
    expect(turnRows()).toHaveLength(1);
    await waitFor(() => {
      expect(bodies).toEqual([
        { run_id: "11111111-1111-4111-8111-111111111111", turn_ended_at: "2026-11-16T11:55:00.000Z" },
      ]);
    });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("a refused Seen brings the row back with one fixed sentence", async () => {
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, ({ request }) =>
        signedJson(request, { detail: { message: "x", error: "collector down" } }, 503),
      ),
    );
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: b4 });
    await user.click(within(turnRows()[0] as HTMLElement).getByRole("button", { name: "Seen" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The collector is not running");
    expect(turnRows()).toHaveLength(2);
  });

  it("the header counts what needs you plus what may be stuck, never a finished turn (B4 defaults)", () => {
    expect(countText(1)).toBe("1 needs you");
    expect(countText(4)).toBe("4 need you");
    // only finished turns: listed, but the header says nothing (the server's count is 0)
    renderWidget(def, { state: "ok", data: b4AttentionBody([], [yourTurnItem()], []) });
    const panel = screen.getByRole("region", { name: "Needs attention" });
    expect(turnRows()).toHaveLength(1);
    expect(within(panel).queryByText(/^\d+ needs? you$/)).not.toBeInTheDocument();
    expect(within(panel).queryByText(ALL_CLEAR_TEXT)).not.toBeInTheDocument();
  });

  it("the header shows the server's count as it is", () => {
    renderWidget(def, { state: "ok", data: { ...b4, count: 7 } });
    expect(
      within(screen.getByRole("region", { name: "Needs attention" })).getByText("7 need you"),
    ).toBeInTheDocument();
  });
});

describe("agents-attention: Open in Claude on B4 rows (B5 follow-up)", () => {
  const DESK = "local_0a1b2c3d-0000-4000-8000-00000000b4d0";
  const DESK2 = "local_0a1b2c3d-0000-4000-8000-00000000b4d1";
  let log: SessionLog;
  let marks: unknown[];
  beforeEach(() => {
    log = { opened: [], answer: "opened" };
    // B9a: no mark may cross into another test. The first test below once ended without waiting for its mark; on a
    // loaded machine the mark reached the server after the next test had started and was recorded there (the same mark
    // twice in "opening a Your turn row also marks it seen"). What isolates the tests is that every test now waits for
    // the marks it sends. The per-test `mine` array alone would not: a late request is matched to whichever handler is
    // installed when it arrives, which is the next test's.
    const mine: unknown[] = [];
    marks = mine;
    setSessionOpener(recordingOpener(log));
    useSessionSupport.setState({ unsupportedAt: 0 });
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
        mine.push(await request.clone().json());
        return signedJson(request, { ok: true, titles: false, labels: 0, hidden: 0, purged: 0 });
      }),
    );
  });
  afterEach(() => {
    setSessionOpener(undefined);
  });

  const withOpen = b4AttentionBody(
    [],
    [
      yourTurnItem({
        run_id: "11111111-1111-4111-8111-111111111111",
        actions: [
          {
            id: "mark-seen",
            run_id: "11111111-1111-4111-8111-111111111111",
            turn_ended_at: "2026-11-16T11:55:00.000Z",
          },
          { id: "open-session", desktop_id: DESK },
        ],
      }),
      yourTurnItem({ run_id: "22222222-2222-4222-8222-222222222222" }), // a CLI session: no open-session action
    ],
    [
      stuckItem({ run_id: "s-1", actions: [{ id: "open-session", desktop_id: DESK2 }] }),
      stuckItem({ run_id: "s-2" }),
    ],
  );

  it("a row with an open-session action has Open in Claude, which opens that session; one without has none", async () => {
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: withOpen });
    const [turnWith, turnWithout] = turnRows();
    const [stuckWith, stuckWithout] = stuckRows();
    expect(within(turnWith as HTMLElement).getByRole("button", { name: "Seen" })).toBeInTheDocument();
    expect(within(turnWithout as HTMLElement).queryByRole("button", { name: "Open in Claude" })).toBeNull();
    expect(within(stuckWithout as HTMLElement).queryByRole("button", { name: "Open in Claude" })).toBeNull();
    await user.click(within(stuckWith as HTMLElement).getByRole("button", { name: "Open in Claude" }));
    await user.click(within(turnWith as HTMLElement).getByRole("button", { name: "Open in Claude" }));
    expect(log.opened).toEqual([DESK2, DESK]);
    await waitFor(() => {
      expect(marks).toHaveLength(1); // the Your turn open's mark, answered within this test
    });
  });

  it("opening a Your turn row also marks it seen, by Seen's path: the row goes at once", async () => {
    // B9a: "at once" = before the mark's answer, which is held until the row is gone. The row goes after the open's
    // promise, outside the click's act(), so React renders it on its own scheduler task; reading the rows right after the
    // click raced that task against user-event's timer, which a loaded machine could lose. Await the state instead.
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    let answered = false;
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
        marks.push(await request.clone().json());
        await held;
        answered = true;
        return signedJson(request, { ok: true, titles: false, labels: 0, hidden: 0, purged: 0 });
      }),
    );
    try {
      const user = userEvent.setup();
      renderWidget(def, { state: "ok", data: withOpen });
      await user.click(within(turnRows()[0] as HTMLElement).getByRole("button", { name: "Open in Claude" }));
      expect(log.opened).toEqual([DESK]);
      await waitFor(() => {
        expect(turnRows()).toHaveLength(1);
      });
      expect(answered).toBe(false); // gone before the server answered the mark
      release();
      // the CLI row (no open-session action) is the one left
      expect(
        within(turnRows()[0] as HTMLElement).queryByRole("button", { name: "Open in Claude" }),
      ).toBeNull();
      await waitFor(() => {
        expect(marks).toEqual([
          { run_id: "11111111-1111-4111-8111-111111111111", turn_ended_at: "2026-11-16T11:55:00.000Z" },
        ]);
      });
      await waitFor(() => {
        expect(answered).toBe(true); // the reply lands within this test, never in the next one
      });
    } finally {
      release(); // a failed assertion above never leaves the handler waiting
    }
  });

  it.each(["unsupported", "invalid"] as const)(
    "an open that fails (%s) leaves the Your turn row and marks nothing",
    async (answer) => {
      log.answer = answer;
      const user = userEvent.setup();
      renderWidget(def, { state: "ok", data: withOpen });
      await user.click(within(turnRows()[0] as HTMLElement).getByRole("button", { name: /Open in Claude/ }));
      await waitFor(() => {
        expect(log.opened).toEqual([DESK]);
      });
      expect(turnRows()).toHaveLength(2);
      expect(marks).toEqual([]);
    },
  );

  it("Copy session name (the app can't be opened) marks nothing", async () => {
    useSessionSupport.setState({ unsupportedAt: Date.now() });
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: withOpen });
    await user.click(within(turnRows()[0] as HTMLElement).getByRole("button", { name: "Copy session name" }));
    expect(turnRows()).toHaveLength(2);
    expect(marks).toEqual([]);
    expect(log.opened).toEqual([]);
  });

  it("opening a May be stuck or a Needs you row marks nothing (they clear on their own)", async () => {
    const user = userEvent.setup();
    renderWidget(def, {
      state: "ok",
      data: b4AttentionBody(
        [attentionItem({ run_id: "w-1", desktop_id: DESK })],
        [],
        [stuckItem({ run_id: "s-1", actions: [{ id: "open-session", desktop_id: DESK2 }] })],
      ),
    });
    await user.click(within(rows()[0] as HTMLElement).getByRole("button", { name: "Open in Claude" }));
    await user.click(within(stuckRows()[0] as HTMLElement).getByRole("button", { name: "Open in Claude" }));
    expect(log.opened).toEqual([DESK, DESK2]);
    expect(rows()).toHaveLength(1);
    expect(stuckRows()).toHaveLength(1);
    expect(marks).toEqual([]);
  });

  it("a Needs you row opens its desktop id, as the Running now board does; one without has no button", async () => {
    const user = userEvent.setup();
    renderWidget(def, {
      state: "ok",
      data: attentionBody([
        attentionItem({ run_id: "w-1", desktop_id: DESK }),
        attentionItem({ run_id: "w-2", desktop_id: null }),
      ]),
    });
    const [withId, withoutId] = rows();
    expect(within(withoutId as HTMLElement).queryByRole("button", { name: "Open in Claude" })).toBeNull();
    await user.click(within(withId as HTMLElement).getByRole("button", { name: "Open in Claude" }));
    expect(log.opened).toEqual([DESK]);
  });

  it("the B4 rows' desktop_id alone opens nothing: only the served action does", () => {
    renderWidget(def, {
      state: "ok",
      data: b4AttentionBody([], [yourTurnItem({ desktop_id: DESK })], [stuckItem({ desktop_id: DESK2 })]),
    });
    expect(screen.queryByRole("button", { name: "Open in Claude" })).not.toBeInTheDocument();
  });

  it("an id that fails B5's rule gets no button", () => {
    renderWidget(def, {
      state: "ok",
      data: b4AttentionBody(
        [],
        [],
        [stuckItem({ actions: [{ id: "open-session", desktop_id: "CANARY-not-an-id" }] })],
      ),
    });
    expect(screen.queryByRole("button", { name: "Open in Claude" })).not.toBeInTheDocument();
  });
});

describe("agents-attention: B8c Launch requests (second review M2: on the Grid layout too)", () => {
  const OTHER = "5e6f7a8b-0000-4000-8000-00000000000d";
  const requestsList = () => screen.findByRole("list", { name: "Open launch requests" });

  it("shows the open requests as their own group instead of all clear, compact in a narrow card", async () => {
    server.use(
      ...agentsHandlers({ launches: launchesBody({ requests: [launchRequest()], requests_on: true }) }),
    );
    renderWidget(def, { state: "ok", data: attentionBody([]) }, "off", { w: 4, h: 6 });
    const list = await requestsList();
    const group = list.closest<HTMLElement>("[data-launch-requests]");
    expect(group).not.toBeNull();
    expect(
      within(group as HTMLElement).getByRole("heading", { name: SECTIONS.requests }),
    ).toBeInTheDocument();
    expect(within(list).getAllByRole("listitem")[0]).toHaveTextContent("implementer");
    expect(screen.queryByText(ALL_CLEAR_TEXT)).not.toBeInTheDocument();
    expect(screen.queryByText(REQUESTS_NOTE)).not.toBeInTheDocument(); // compact: no note line
    expect(screen.getByRole("button", { name: "Review the request for implementer" })).toBeInTheDocument();
  });

  it("b9b F8: the header counts the open requests too, as the sidebar badge and the Needs you card do", async () => {
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          requests: [launchRequest(), launchRequest({ request_id: OTHER, slot: 5 })],
        }),
      }),
    );
    renderWidget(def, { state: "ok", data: body }, "off", { w: 5, h: 6 });
    const panel = screen.getByRole("region", { name: "Needs attention" });
    expect(await within(panel).findByText(countText(5))).toBeInTheDocument(); // 3 runs + 2 requests
  });

  it("a wide card keeps the note; nothing open, nothing shown (all clear stays)", async () => {
    server.use(...agentsHandlers({ launches: launchesBody({ requests: [launchRequest()] }) }));
    const wide = renderWidget(def, { state: "ok", data: attentionBody([]) }, "off", {
      w: REQUESTS_COMPACT_BELOW_W,
      h: 6,
    });
    await requestsList();
    expect(screen.getByText(REQUESTS_NOTE)).toBeInTheDocument();
    wide.unmount();
    server.use(...agentsHandlers({ launches: launchesBody() }));
    renderWidget(def, { state: "ok", data: attentionBody([]) }, "off", { w: 4, h: 6 });
    expect(await screen.findByText(ALL_CLEAR_TEXT)).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Open launch requests" })).not.toBeInTheDocument();
  });

  it("Dismiss and Dismiss all go the same path as the Agents page's group", async () => {
    const dismissed: unknown[] = [];
    server.use(
      ...agentsHandlers({
        launches: launchesBody({
          requests: [launchRequest(), launchRequest({ request_id: OTHER, slot: 5 })],
        }),
      }),
      http.post(`${AGENTS_BASE}/api/agents/launch/requests/dismiss`, async ({ request }) => {
        dismissed.push(JSON.parse(await request.clone().text()));
        return signedJson(request, { ok: true, dismissed: 1 });
      }),
    );
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: attentionBody([attentionItem()]) }, "off", { w: 4, h: 6 });
    const list = await requestsList();
    expect(rows()).toHaveLength(1); // the Needs you rows stay
    const [first] = within(list).getAllByRole("button", { name: "Dismiss the request for implementer" });
    if (first === undefined) throw new Error("no Dismiss button");
    await user.click(first);
    await user.click(screen.getByRole("button", { name: "Dismiss all" }));
    await waitFor(() => {
      expect(dismissed).toEqual([{ request_id: REQUEST_ID }, { all: true }]);
    });
  });
});

describe("agents-attention: B4 words", () => {
  it("stuckText and seenProblem are fixed words and the server's numbers", () => {
    expect(stuckText(stuckItem({ rule: "no_activity" }), 30)).toBe("No activity for 1 min");
    expect(stuckText(stuckItem({ rule: "no_activity" }), 1260)).toBe("No activity for 21 min");
    expect(stuckText(stuckItem({ rule: "tool_failures", count: 4, tool: null }), 0)).toBe(
      "A tool failed 4 times in a row",
    );
    expect(stuckText(stuckItem({ rule: "api_retries", count: 6 }), 0)).toBe("6 API retries in a row");
    expect(seenProblem(new Error("CANARY"))).toBe("It could not be marked seen.");
    expect(seenProblem(new ApiError(503, "CANARY", "collector down"))).toContain("collector is not running");
  });
});

/* --- 5.2 BW: when the held-back work ended ------------------------------------------------------------------------- */

describe("agents-attention: 5.2 BW the held-back work's end", () => {
  const ended = "2026-11-27T10:00:00.000Z";
  const held = (workEndedAt: string | null, workLabel: "tests" | "other" | null, seconds: number) =>
    yourTurnItem({ ended_at: ended, seconds, work_ended_at: workEndedAt, work_label: workLabel });

  it.each([
    ["tests, just now", held("2026-11-27T10:08:30.000Z", "tests", 540), "tests ended just now"],
    ["tests, minutes ago", held("2026-11-27T10:04:00.000Z", "tests", 540), "tests ended 5m ago"],
    ["other work", held("2026-11-27T10:08:50.000Z", "other", 540), "background work ended just now"],
    ["no label", held("2026-11-27T10:01:00.000Z", null, 540), "background work ended 8m ago"],
    ["nothing held it back", held(null, null, 540), ""],
    ["an unreadable time", held("not a time", "tests", 540), ""],
  ])("words it: %s", (_name, item, text) => {
    expect(workEndedText(item, item.seconds)).toBe(text);
  });

  it("shows it after Finished on the row, and nothing more when nothing held the turn back", () => {
    const data = b4AttentionBody(
      [],
      [
        {
          ...held("2026-11-27T10:08:30.000Z", "tests", 540),
          run_id: "11111111-1111-4111-8111-111111111111",
        },
        yourTurnItem({ run_id: "22222222-2222-4222-8222-222222222222", ended_at: ended, seconds: 60 }),
      ],
      [],
    );
    renderWidget(def, { state: "ok", data });
    expect(turnRows()[0]).toHaveTextContent("Finished · tests ended just now");
    expect(turnRows()[0]).toHaveTextContent("9m ago"); // the finish time stays the turn end's
    expect(turnRows()[1]).toHaveTextContent("Finished");
    expect(turnRows()[1]).not.toHaveTextContent("ended");
  });

  it("an older collector without the fields parses as nothing held back", () => {
    const old: Record<string, unknown> = { ...yourTurnItem() };
    delete old["work_ended_at"];
    delete old["work_label"];
    const parsed = yourTurnItemSchema.parse(old);
    expect([parsed.work_ended_at, parsed.work_label]).toEqual([null, null]);
  });
});

/* --- 5.3 E2b item 5: Seen on a failed row ------------------------------------------------------------------------- */
describe("agents-attention: Seen on a failed row (5.3 E2b item 5)", () => {
  it("only a failed row has Seen, beside its Snooze", () => {
    renderWidget(def, { state: "ok", data: body });
    const [approval, input, failed] = rows();
    expect(within(approval as HTMLElement).queryByRole("button", { name: "Seen" })).not.toBeInTheDocument();
    expect(within(input as HTMLElement).queryByRole("button", { name: "Seen" })).not.toBeInTheDocument();
    const seen = within(failed as HTMLElement).getByRole("button", { name: "Seen" });
    expect(seen).toHaveAttribute("title", FAILED_SEEN_TITLE);
  });

  it("hides the failed row at once and sends the run and the failure's time, by the Your turn Seen's own change", async () => {
    const bodies: unknown[] = [];
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
        bodies.push(await request.clone().json());
        return signedJson(request, { ok: true, titles: false, labels: 0, hidden: 0, purged: 0 });
      }),
    );
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: body });
    const failed = body.items[2];
    await user.click(within(rows()[2] as HTMLElement).getByRole("button", { name: "Seen" }));
    expect(rows()).toHaveLength(2);
    await waitFor(() => {
      expect(bodies).toEqual([{ run_id: failed?.run_id, turn_ended_at: failed?.since }]);
    });
  });

  it("a refused Seen brings the failed row back with one fixed sentence", async () => {
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, ({ request }) =>
        signedJson(request, { detail: { message: "x", error: "collector down" } }, 503),
      ),
    );
    const user = userEvent.setup();
    renderWidget(def, { state: "ok", data: body });
    await user.click(within(rows()[2] as HTMLElement).getByRole("button", { name: "Seen" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The collector is not running");
    expect(rows()).toHaveLength(3);
  });
});
