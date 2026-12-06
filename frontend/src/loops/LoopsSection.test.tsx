import { screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { PresenceError, setPresenceSigner, type PresenceSigner } from "@/security/presenceSigner";
import { AgentsPage, CARDS_KEY } from "@/agents/AgentsPage";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import { http, HttpResponse } from "msw";
import { AGENTS_BASE, agentsHandlers, attentionBody, signedJson } from "@/test/agents";
import { useSettings } from "@/settings";
import { server } from "@/test/server";
import { takeConsoleCalls } from "@/test/console-guard";
import { renderWidget } from "@/widgets/test-utils";
import attentionDef from "@/widgets/agents-attention/index";
import { ALL_CLEAR_TEXT } from "@/widgets/agents-attention/AgentsAttention";
import type { Approved, LoopOptions } from "./api";
import {
  BLOCKED_TEXT,
  STALE_TEXT,
  LOOP_HISTORY_KEY,
  LoopList,
  LoopsSection,
  PAGE_CARDS_KEY,
  useLoopNav,
} from "./LoopsSection";
import { LOOP_CARDS_HEADING, LOOPS_UNCHECKED_TEXT } from "./NeedsYouLoops";
import { BANNED_WORDS, findIn, findOutsideFolds, RAW_ID } from "./scan";
import { runDateText, taskKey } from "./tasks";
import { FIXTURE_ROWS, FIXTURES, fixture, loopsHandlers, must, optionsBody, rowOf } from "./testing";
import { LOOPS_KEY, loopOptionsSchema } from "./api";
import { moneyText, rowState } from "./words";

/* The Agents page's Loops card (the hook-in), the list, opening a loop, and the cards in Needs you. */

const ALL_DETAILS = Object.values(FIXTURES).map((f) => f.detail);

/** A Windows Hello stand-in that signs with `sign` (as LoopPage.test.tsx's). */
function signerWith(sign: PresenceSigner["sign"]): PresenceSigner {
  return {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign,
  };
}

/** An element's accessible description: the text of the elements its aria-describedby names, in order. */
function accessibleDescription(el: HTMLElement): string {
  return (el.getAttribute("aria-describedby") ?? "")
    .split(/\s+/)
    .filter((id) => id !== "")
    .map((id) => document.getElementById(id)?.textContent ?? "")
    .join(" ");
}

afterEach(() => {
  setPresenceSigner(null);
});

beforeEach(() => {
  resetStores();
  mockApi();
  useLoopNav.setState({ open: null, n: 0, last: null, mounted: 0 });
  server.use(...loopsHandlers({ rows: FIXTURE_ROWS, details: ALL_DETAILS }));
});

/** s5-loops-list: the options as the collector sends them (loop.json's names, so a task matches its repo). */
function taskOptions(
  cal: Approved = null,
  pipe: Approved = null,
  over: { pipeProblem?: string } = {},
): LoopOptions {
  const base = optionsBody();
  return optionsBody({
    repos: [
      { ...must(base.repos[0]), name: "calendar", approved: cal },
      { ...must(base.repos[1]), name: "pipeline", approved: pipe, problem: over.pipeProblem ?? null },
      must(base.repos[2]),
    ],
  });
}
const approvedAs = (version: number | null, unseen: number | null): Approved => ({
  commit: "a".repeat(40),
  version,
  unseen,
});
const CAL_GOAL = fixture("approved").loop.goal ?? "";
const PIPE_GOAL = fixture("mid-loop").loop.goal ?? "";
const ARITH_GOAL = fixture("outer").loop.goal ?? ""; // 5.2 D4: a third task (free checks, advice, the rough band)

/** A task card, by its title (the goal). */
function taskCard(goal: string): HTMLElement {
  return must(screen.getByRole("heading", { level: 3, name: goal }).closest("li"), `the card for ${goal}`);
}

/** The run ids whose detail was asked for (every detail route answer goes through it). */
function countDetails(): string[] {
  const seen: string[] = [];
  server.use(
    http.get(`${AGENTS_BASE}/api/agents/loops/:id`, ({ request, params }) => {
      const id = String(params["id"]);
      seen.push(id);
      const found = ALL_DETAILS.find((d) => d.run_id === id);
      return found === undefined
        ? signedJson(request, { detail: { message: "no such loop", error: "not found" } }, 404)
        : signedJson(request, found);
    }),
  );
  return seen;
}

describe("the Loops list: one card per loop task", () => {
  it("groups 7 calendar, 2 pipeline and 1 arithmetic run into 3 cards, running first, newest first; the count is tasks", async () => {
    server.use(...loopsHandlers({ rows: FIXTURE_ROWS, details: ALL_DETAILS, options: taskOptions() }));
    renderApp(<LoopsSection />);
    const list = await screen.findByRole("list", { name: "Loops" });
    expect(
      within(list)
        .getAllByRole("heading", { level: 3 })
        .map((h) => h.textContent),
    ).toEqual([CAL_GOAL, PIPE_GOAL, ARITH_GOAL]);
    expect(within(taskCard(CAL_GOAL)).getByText("7 runs", { exact: false })).toHaveTextContent(
      `7 runs · ${moneyText(FIXTURE_ROWS.filter((r) => r.name === "calendar").reduce((s, r) => s + r.spent_usd, 0))} spent all time`,
    );
    expect(within(taskCard(PIPE_GOAL)).getByText(/^2 runs · /)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Loops 3", expanded: true })).toBeInTheDocument();
    expect(screen.getByText("3 waiting for your OK")).toBeInTheDocument(); // the card's header, as before
    expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
    expect(findOutsideFolds(document.body, RAW_ID)).toEqual([]);
  });

  it("a running card shows each run's state, spend, Open and Stop…; an idle one says Idle", async () => {
    const posts: [string, Record<string, unknown>][] = [];
    server.use(
      ...loopsHandlers({
        rows: [rowOf("mid-loop"), rowOf("crash-streak"), rowOf("approved")],
        details: ALL_DETAILS,
        options: taskOptions(),
        onPost: (route, body) => posts.push([route, body]),
      }),
    );
    const user = userEvent.setup();
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    const running = taskCard(PIPE_GOAL);
    expect(running).toHaveTextContent("Running: trying version 8, 5 of 10");
    expect(running).toHaveTextContent("$2.03 spent of $25.00");
    expect(within(running).getByRole("button", { name: "Open" })).toHaveAccessibleDescription(
      `${PIPE_GOAL} Running: trying version 8, 5 of 10`,
    );
    const idle = taskCard(CAL_GOAL);
    expect(within(idle).getByText("Idle")).toBeInTheDocument();
    expect(within(idle).queryByRole("button", { name: "Stop…" })).toBeNull();
    expect(within(idle).getByRole("button", { name: "History (2)", expanded: false })).toBeInTheDocument();
    // Stop… is the loop page's own control: one confirming line, then the signed stop request
    await user.click(within(running).getByRole("button", { name: "Stop…" }));
    expect(within(running).getByText(/^Stop this loop\?/)).toBeInTheDocument();
    await user.click(within(running).getByRole("button", { name: "Stop the loop" }));
    expect(await within(running).findByRole("status")).toHaveTextContent("Stopping:");
    expect(posts.filter(([route]) => route === "stop")).toEqual([
      ["stop", { run_id: rowOf("mid-loop").run_id }],
    ]);
  });

  it("a waiting card's 'waiting for your OK' stays on the card", async () => {
    server.use(...loopsHandlers({ rows: [rowOf("pending")], details: ALL_DETAILS }));
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    expect(
      within(taskCard(CAL_GOAL)).getByText("Waiting for your OK on version 3 (still running: try 2 of 10)"),
    ).toBeInTheDocument();
  });

  it.each([
    ["with approval", approvedAs(3, 0.665), "Version 3, 0.665 on unseen days"],
    ["with approval but no unseen score", approvedAs(3, null), "Version 3 (no unseen score recorded)"],
    ["with no approval", null, "None yet"],
  ])("C9 U-4: the approved version %s", (_case, approved, text) => {
    renderApp(
      <LoopList
        rows={[rowOf("approved")]}
        options={taskOptions(approved)}
        loading={false}
        failed={null}
        onOpen={() => undefined}
      />,
    );
    const best = within(taskCard(CAL_GOAL)).getByText("Approved version");
    expect(best.nextElementSibling).toHaveTextContent(text);
    expect(screen.queryByText("Best so far")).toBeNull();
  });

  it("the approved version is left out with no options match (or before the options come)", () => {
    const { unmount } = renderApp(
      <LoopList
        rows={[rowOf("approved")]}
        options={optionsBody()}
        loading={false}
        failed={null}
        onOpen={() => undefined}
      />,
    );
    expect(within(taskCard(CAL_GOAL)).queryByText("Approved version")).toBeNull();
    unmount();
    renderApp(<LoopList rows={[rowOf("approved")]} loading={false} failed={null} onOpen={() => undefined} />);
    expect(within(taskCard(CAL_GOAL)).queryByText("Approved version")).toBeNull();
  });

  it("C9 U-15: a task whose goal is not served (privacy semi and full) is titled by its loop's name", () => {
    renderApp(
      <LoopList
        rows={[{ ...rowOf("approved"), goal: null }]}
        loading={false}
        failed={null}
        onOpen={() => undefined}
      />,
    );
    expect(screen.getByRole("heading", { level: 3, name: rowOf("approved").name })).toBeInTheDocument();
  });

  it("C9 E-6: a failed refresh keeps the rows listed, with a small notice (none when the refresh worked)", () => {
    const stale = renderApp(
      <LoopList rows={[rowOf("approved")]} loading={false} failed={null} stale onOpen={() => undefined} />,
    );
    expect(screen.getByText(STALE_TEXT)).toHaveAttribute("role", "status");
    expect(taskCard(CAL_GOAL)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    stale.unmount();
    const empty = renderApp(
      <LoopList rows={[]} loading={false} failed={null} stale onOpen={() => undefined} />,
    );
    expect(screen.getByText(STALE_TEXT)).toBeInTheDocument();
    expect(screen.getByText("No loops yet. Start one with New loop.")).toBeInTheDocument();
    empty.unmount();
    renderApp(<LoopList rows={[rowOf("approved")]} loading={false} failed={null} onOpen={() => undefined} />);
    expect(screen.queryByText(STALE_TEXT)).toBeNull();
  });

  it("C9 E-6: the Loops card keeps its rows when a refetch fails", async () => {
    server.use(...loopsHandlers({ rows: [rowOf("approved")], details: ALL_DETAILS }));
    const { data } = renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/loops`, () =>
        HttpResponse.json({ detail: { message: "internal error", error: "boom" } }, { status: 500 }),
      ),
    );
    await data.queryClient.refetchQueries({ queryKey: [LOOPS_KEY] });
    expect(await screen.findByText(STALE_TEXT)).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Loops" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("the Latest start line: shown when the newest start beats the approved score, skipped for the same number", async () => {
    // the repeats run starts at version 5 (0.600 on unseen days)
    const beaten = taskOptions(approvedAs(3, 0.55));
    const sameNumber = taskOptions(approvedAs(5, 0.55)); // a newer grader's score for the same version: not a new start
    function Switch() {
      const [options, setOptions] = useState(beaten);
      return (
        <>
          <button
            type="button"
            onClick={() => {
              setOptions(sameNumber);
            }}
          >
            same number
          </button>
          <LoopList
            rows={[rowOf("repeats")]}
            options={options}
            loading={false}
            failed={null}
            onOpen={() => undefined}
          />
        </>
      );
    }
    renderApp(<Switch />);
    expect(
      await screen.findByText("Latest start: v5, 0.600 on unseen days (not approved)"),
    ).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "same number" }));
    expect(screen.queryByText(/^Latest start/)).toBeNull();
    expect(within(taskCard(CAL_GOAL)).getByText("Approved version").nextElementSibling).toHaveTextContent(
      "Version 5, 0.550 on unseen days",
    );
  });

  it("C9 E-5: a history line's date is its row's started_at, before its detail comes and over the feed's first line", async () => {
    const early = { ...rowOf("approved"), started_at: must(rowOf("approved").started_at) - 86_400 };
    const rows = FIXTURE_ROWS.map((r) => (r.run_id === early.run_id ? early : r));
    // the approved run's detail is not served (its line has only its row); the others are
    server.use(...loopsHandlers({ rows, details: ALL_DETAILS.filter((d) => d.run_id !== early.run_id) }));
    const user = userEvent.setup();
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    await user.click(within(taskCard(CAL_GOAL)).getByRole("button", { name: "History (4)" }));
    const history = screen.getByRole("list", { name: "Ended runs, newest first" });
    const line = must(within(history).getAllByRole("listitem")[1]);
    const date = must(runDateText({ started_at: early.started_at }));
    expect(date).not.toBe(runDateText(fixture("approved"))); // a day before the run's first feed line
    expect(line.textContent.startsWith(`${date} · Stopped: all 3 tries done`)).toBe(true);
  });

  it("history: folded by default, its details asked for only when it opens, remembered across a remount", async () => {
    const seen = countDetails();
    const ended = [rowOf("crash-streak"), rowOf("approved"), rowOf("plateau"), rowOf("stopped-by-you")];
    const user = userEvent.setup();
    const first = renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    const toggle = within(taskCard(CAL_GOAL)).getByRole("button", { name: "History (4)", expanded: false });
    await waitFor(() => {
      expect(seen).toContain(rowOf("setting-up").run_id); // the card's own detail: its newest run
    });
    expect(seen.filter((id) => ended.some((r) => r.run_id === id))).toEqual([]);
    await user.click(toggle);
    const history = screen.getByRole("list", { name: "Ended runs, newest first" });
    const lines = within(history).getAllByRole("listitem");
    // while the details come, each line has its words and spend from the list row
    expect(lines).toHaveLength(ended.length);
    ended.forEach((r, i) => {
      expect(lines[i]).toHaveTextContent(`${moneyText(r.spent_usd)} of ${moneyText(r.cost_cap_usd)}`);
    });
    expect(lines[2]).toHaveTextContent("Stopped: 3 versions in a row were rejected by the rules");
    expect(lines[3]).toHaveTextContent("Stopped by you");
    const approvedDate = must(runDateText(fixture("approved")));
    await waitFor(() => {
      expect(lines[1]).toHaveTextContent(
        `${approvedDate} · Stopped: all 3 tries done · top score 0.680 on unseen days`,
      );
    });
    expect(new Set(seen.filter((id) => ended.some((r) => r.run_id === id)))).toEqual(
      new Set(ended.map((r) => r.run_id)),
    );
    expect(window.localStorage.getItem(LOOP_HISTORY_KEY)).toContain(
      `"${taskKey("calendar", CAL_GOAL)}":true`,
    );
    first.unmount();
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    expect(
      within(taskCard(CAL_GOAL)).getByRole("button", { name: "History (4)", expanded: true }),
    ).toBeInTheDocument();
  });

  it("New loop on a card preselects its repo; the top-level button preselects none", async () => {
    server.use(...loopsHandlers({ rows: FIXTURE_ROWS, details: ALL_DETAILS, options: taskOptions() }));
    const user = userEvent.setup();
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    await user.click(within(taskCard(PIPE_GOAL)).getByRole("button", { name: "New loop" }));
    const dialog = await screen.findByRole("dialog", { name: "New loop" });
    expect(await within(dialog).findByRole("radio", { name: "pipeline" })).toBeChecked();
    await user.keyboard("{Escape}");
    await user.click(within(taskCard(CAL_GOAL)).getByRole("button", { name: "New loop" }));
    expect(await screen.findByRole("radio", { name: "calendar" })).toBeChecked();
    await user.keyboard("{Escape}");
    // the top-level button: the dialog's own default (the first usable repo), whatever a card chose before
    const head = must(screen.getByText(/^Self-improvement loops/).parentElement);
    await user.click(within(head).getByRole("button", { name: "New loop" }));
    expect(await screen.findByRole("radio", { name: "calendar" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "pipeline" })).not.toBeChecked();
  });

  it("New loop on a card whose repo can't start a loop is off, and says why (never another task's repo)", async () => {
    server.use(
      ...loopsHandlers({
        rows: FIXTURE_ROWS,
        details: ALL_DETAILS,
        options: taskOptions(null, null, { pipeProblem: "A loop is already running on this repository." }),
      }),
    );
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    const pipeNew = await within(taskCard(PIPE_GOAL)).findByRole("button", { name: "New loop" });
    await waitFor(() => {
      expect(pipeNew).toBeDisabled();
    });
    expect(pipeNew).toHaveAccessibleDescription(`${PIPE_GOAL} ${BLOCKED_TEXT}`);
    expect(within(taskCard(PIPE_GOAL)).getByText(BLOCKED_TEXT)).toBeVisible();
    const calNew = within(taskCard(CAL_GOAL)).getByRole("button", { name: "New loop" });
    expect(calNew).toBeEnabled();
    expect(calNew).toHaveAccessibleDescription(CAL_GOAL);
  });

  it("each run's Open and Stop… and each History toggle are described apart (goal and state line)", async () => {
    server.use(...loopsHandlers({ rows: FIXTURE_ROWS, details: ALL_DETAILS }));
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    const cal = taskCard(CAL_GOAL);
    const states = [rowOf("setting-up"), rowOf("pending"), rowOf("repeats")].map(rowState);
    const want = states.map((s) => `${CAL_GOAL} ${s}`);
    expect(within(cal).getAllByRole("button", { name: "Open" }).map(accessibleDescription)).toEqual(want);
    expect(within(cal).getAllByRole("button", { name: "Stop…" }).map(accessibleDescription)).toEqual(want);
    expect(within(cal).getByRole("button", { name: "History (4)" })).toHaveAccessibleDescription(CAL_GOAL);
  });

  it("an ended run's detail is read once: a remount or Back sends no new request for it", async () => {
    const seen = countDetails();
    const ended = [rowOf("crash-streak"), rowOf("approved"), rowOf("plateau"), rowOf("stopped-by-you")];
    const endedAsked = () => seen.filter((id) => ended.some((r) => r.run_id === id)).length;
    const user = userEvent.setup();
    const first = renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    await user.click(within(taskCard(CAL_GOAL)).getByRole("button", { name: "History (4)" }));
    await waitFor(() => {
      expect(endedAsked()).toBe(4);
    });
    // every line's detail has come (the date leads each line): a request cut short by leaving would be asked again
    await waitFor(() => {
      for (const line of within(screen.getByRole("list", { name: "Ended runs, newest first" })).getAllByRole(
        "listitem",
      ))
        expect(line.textContent).toMatch(/^\w{3}, \w{3} \d{1,2}, \d\d:\d\d · /);
    });
    // Back from a running loop (the list remounts)
    await user.click(must(within(taskCard(PIPE_GOAL)).getAllByRole("button", { name: "Open" })[0]));
    await screen.findByRole("heading", { level: 3, name: PIPE_GOAL });
    await user.click(screen.getByRole("button", { name: "← All loops" }));
    await screen.findByRole("list", { name: "Ended runs, newest first" });
    await waitFor(() => {
      expect(seen.filter((id) => id === rowOf("setting-up").run_id).length).toBeGreaterThan(1); // running: re-read
    });
    expect(endedAsked()).toBe(4);
    // a stop elsewhere re-reads the list, the options and that run, never the ended runs
    await user.click(must(within(taskCard(PIPE_GOAL)).getAllByRole("button", { name: "Stop…" })[0]));
    await user.click(within(taskCard(PIPE_GOAL)).getByRole("button", { name: "Stop the loop" }));
    await within(taskCard(PIPE_GOAL)).findByRole("status");
    expect(endedAsked()).toBe(4);
    first.unmount();
    expect(endedAsked()).toBe(4);
  });

  it("after an approval the options are read again and the card shows the new approved version", async () => {
    let committed = false;
    let optionsAsked = 0;
    server.use(
      // first: it answers the options before loopsHandlers' fixed answer
      http.post(`${AGENTS_BASE}/api/agents/loops/options`, ({ request }) => {
        optionsAsked += 1;
        return signedJson(request, taskOptions(committed ? approvedAs(3, 0.71) : approvedAs(1, 0.64)));
      }),
      ...loopsHandlers({
        rows: [rowOf("pending")],
        details: ALL_DETAILS,
        onPost: (route) => {
          if (route === "card/commit") committed = true;
        },
      }),
    );
    setPresenceSigner(signerWith(() => Promise.resolve("c2ln")));
    const user = userEvent.setup();
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    expect(
      await within(taskCard(CAL_GOAL)).findByText("Version 1, 0.640 on unseen days"),
    ).toBeInTheDocument();
    const asked = optionsAsked;
    await user.click(within(taskCard(CAL_GOAL)).getByRole("button", { name: "Open" }));
    await user.click(await screen.findByRole("button", { name: "Approve" }));
    const dialog = await screen.findByRole("dialog", { name: "Approve version 3?" });
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(optionsAsked).toBeGreaterThan(asked);
    });
    await user.click(screen.getByRole("button", { name: "← All loops" }));
    expect(
      await within(taskCard(CAL_GOAL)).findByText("Version 3, 0.710 on unseen days"),
    ).toBeInTheDocument();
  });

  it.each(["off", "semi", "full"] as const)(
    "privacy %s: no repo name anywhere on the cards or their history",
    async (privacy) => {
      useSettings.setState({ privacy });
      server.use(
        ...loopsHandlers({
          rows: FIXTURE_ROWS,
          details: ALL_DETAILS,
          options: taskOptions(approvedAs(2, 0.68)),
        }),
      );
      const user = userEvent.setup();
      renderApp(<LoopsSection />);
      await screen.findByRole("list", { name: "Loops" });
      await user.click(within(taskCard(CAL_GOAL)).getByRole("button", { name: "History (4)" }));
      await waitFor(() => {
        expect(within(taskCard(CAL_GOAL)).getAllByText(/ · top score \d/).length).toBeGreaterThan(0);
      });
      // C9 U-4: a run's top score is told apart from the approved version (v2 here); each line's detail comes on its
      // own, so wait for that run's line too
      expect(
        (await within(taskCard(CAL_GOAL)).findAllByText(/top score 0\.680 on unseen days \(approved\)/))
          .length,
      ).toBeGreaterThan(0);
      const repoNames = ALL_DETAILS.flatMap((d) => (d.meta.repo === null ? [] : [d.meta.repo]));
      expect(repoNames.length).toBeGreaterThan(0);
      const text = document.body.textContent;
      for (const name of [
        ...repoNames,
        ...optionsBody().repos.flatMap((r) => (r.name === null ? [] : [r.name])),
      ])
        expect(text).not.toContain(name);
      expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
      expect(findOutsideFolds(document.body, RAW_ID)).toEqual([]);
    },
  );

  it("open a running loop, go back: the focus returns to its Open button", async () => {
    const user = userEvent.setup();
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    const open = within(taskCard(PIPE_GOAL)).getAllByRole("button", { name: "Open" })[0];
    await user.click(must(open));
    const title = await screen.findByRole("heading", { level: 3, name: PIPE_GOAL });
    await waitFor(() => {
      expect(title).toHaveFocus();
    });
    await user.click(screen.getByRole("button", { name: "← All loops" }));
    await screen.findByRole("list", { name: "Loops" });
    await waitFor(() => {
      expect(within(taskCard(PIPE_GOAL)).getAllByRole("button", { name: "Open" })[0]).toHaveFocus();
    });
  });

  it("open an ended run from the history, read its story, go back: the focus returns to its line", async () => {
    const user = userEvent.setup();
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    await user.click(within(taskCard(CAL_GOAL)).getByRole("button", { name: "History (4)" }));
    const line = must(
      within(screen.getByRole("list", { name: "Ended runs, newest first" }))
        .getAllByRole("listitem")
        .find((l) => l.textContent.includes("crashes in a row")),
    );
    expect(within(line).getByRole("button", { name: "Open" })).toHaveAccessibleDescription(
      expect.stringContaining(CAL_GOAL),
    );
    await user.click(within(line).getByRole("button", { name: "Open" }));
    const title = await screen.findByRole("heading", { level: 3, name: CAL_GOAL });
    await waitFor(() => {
      expect(title).toHaveFocus();
    });
    expect(screen.getByLabelText("The loop's story")).toHaveTextContent("Stopped: 3 crashes in a row");
    await user.click(screen.getByRole("button", { name: "← All loops" }));
    const back = await screen.findByRole("list", { name: "Ended runs, newest first" });
    await waitFor(() => {
      expect(
        within(
          must(
            within(back)
              .getAllByRole("listitem")
              .find((l) => l.textContent.includes("crashes in a row")),
          ),
        ).getByRole("button", { name: "Open" }),
      ).toHaveFocus();
    });
  });

  it("the card folds and remembers it under the page cards' key", async () => {
    expect(PAGE_CARDS_KEY).toBe(CARDS_KEY);
    const user = userEvent.setup();
    renderApp(<LoopsSection />);
    await user.click(await screen.findByRole("button", { name: "Loops 3", expanded: true }));
    expect(screen.queryByRole("list", { name: "Loops" })).toBeNull();
    expect(window.localStorage.getItem(CARDS_KEY)).toContain('"loops":false');
  });

  it("empty, loading and failed lists each say so", () => {
    const { rerender } = renderApp(
      <LoopList rows={[]} loading={false} failed={null} onOpen={() => undefined} />,
    );
    expect(screen.getByText("No loops yet. Start one with New loop.")).toBeInTheDocument();
    rerender(<LoopList rows={[]} loading failed={null} onOpen={() => undefined} />);
    expect(screen.getByText("Listing the loops…")).toBeInTheDocument();
    rerender(
      <LoopList rows={[]} loading={false} failed="The loops could not be listed." onOpen={() => undefined} />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("The loops could not be listed.");
  });
});

describe("the Agents page hook-in", () => {
  it("the page shows the Loops card", async () => {
    renderApp(<AgentsPage />);
    expect(await screen.findByRole("list", { name: "Loops" })).toBeInTheDocument();
  });
});

describe("Needs you: the promotion cards", () => {
  it("the attention list shows each waiting card with Approve, Turn down and Open loop, and no All clear", async () => {
    server.use(...agentsHandlers({ attention: attentionBody([]) }));
    useLoopNav.setState({ mounted: 1 }); // a Loops card on screen, as on the Agents page
    renderWidget(attentionDef, { state: "ok", data: attentionBody([]) });
    expect(await screen.findByRole("heading", { name: LOOP_CARDS_HEADING })).toBeInTheDocument();
    const pending = await screen.findByRole("region", { name: /^Version 3 beat version 1 on unseen days/ });
    const decision = within(pending).getByRole("group", { name: "Your decision on version 3" });
    expect(
      within(decision)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Approve", "Turn down", "Open loop"]);
    expect(
      await screen.findByRole("region", {
        name: /^Version 5 beat active version 3 on unseen \w+ by \+\d\.\d{3} · cost \$\d+\.\d\d · Approve 5\?$/,
      }),
    ).toBeInTheDocument();
    expect(screen.queryByText(ALL_CLEAR_TEXT)).toBeNull();
    // C9 U-2: each card says which loop it is from (D9 P-7: led by its name) and when that run started
    const loopLine = must(pending.querySelector("[data-card-loop]"));
    expect(loopLine.textContent).toBe(
      `calendar: ${CAL_GOAL} · started ${must(runDateText(fixture("pending")))}`,
    );
    expect(loopLine.compareDocumentPosition(within(pending).getByRole("heading"))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    await userEvent.setup().click(within(pending).getByRole("button", { name: "Open loop" }));
    expect(useLoopNav.getState().open).toBe(fixture("pending").run_id);
  });

  it("C9 U-2: without a served goal the card names the loop", async () => {
    const hidden = ALL_DETAILS.map((d) => ({ ...d, loop: { ...d.loop, goal: null } }));
    server.use(
      ...loopsHandlers({
        rows: FIXTURE_ROWS.map((r) => ({ ...r, goal: null })),
        details: hidden,
      }),
    );
    renderWidget(attentionDef, { state: "ok", data: attentionBody([]) });
    const pending = await screen.findByRole("region", { name: /^Version 3 beat version 1 on unseen days/ });
    expect(must(pending.querySelector("[data-card-loop]")).textContent).toMatch(/^calendar · started /);
  });

  it("without a Loops card on screen (the Grid), the cards offer no Open loop", async () => {
    renderWidget(attentionDef, { state: "ok", data: attentionBody([]) });
    const pending = await screen.findByRole("region", { name: /^Version 3 beat version 1 on unseen days/ });
    expect(
      within(pending)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Approve", "Turn down"]);
  });

  it("the loops can't be read: a short note instead of All clear (review L-d)", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/loops`, () =>
        HttpResponse.json({ detail: { message: "internal error", error: "boom" } }, { status: 500 }),
      ),
    );
    renderWidget(attentionDef, { state: "ok", data: attentionBody([]) });
    expect(await screen.findByText(LOOPS_UNCHECKED_TEXT)).toBeInTheDocument();
    expect(screen.queryByText(ALL_CLEAR_TEXT)).toBeNull();
  });

  it("a server without loop routes (404) has no loops: All clear stays", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/loops`, () =>
        HttpResponse.json({ detail: { message: "Not Found", error: "not found" } }, { status: 404 }),
      ),
    );
    renderWidget(attentionDef, { state: "ok", data: attentionBody([]) });
    expect(await screen.findByText(ALL_CLEAR_TEXT)).toBeInTheDocument();
    expect(screen.queryByText(LOOPS_UNCHECKED_TEXT)).toBeNull();
  });

  it("no waiting loops: nothing is added and All clear stays", async () => {
    server.use(
      ...loopsHandlers({
        rows: FIXTURE_ROWS.filter((r) => r.pending_version === null),
        details: ALL_DETAILS,
      }),
    );
    renderWidget(attentionDef, { state: "ok", data: attentionBody([]) });
    expect(await screen.findByText(ALL_CLEAR_TEXT)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: LOOP_CARDS_HEADING })).toBeNull();
  });

  it("Open loop on the Agents page opens that loop in the Loops card", async () => {
    renderApp(<AgentsPage />);
    const pending = await screen.findByRole("region", { name: /^Version 3 beat version 1 on unseen days/ });
    await userEvent.setup().click(within(pending).getByRole("button", { name: "Open loop" }));
    const title = await screen.findByRole("heading", { level: 3, name: CAL_GOAL });
    await waitFor(() => {
      expect(title).toHaveFocus();
    });
  });
});

/* --- 5.3 FX1: the health line while the loop state file can't be read ---------------------------------------------- */
describe("the Loops page's state line (5.3 FX1)", () => {
  // the backend's sentence (core/agents/loop_wiring.py STATE_UNREADABLE_LINE), shown verbatim: its one home is there
  const NOTE =
    "The dashboard's loop state file (launches.json) could not be read, so no loop can start until it is repaired. " +
    "To repair it, move the file away or delete it, then restart the collector: the dashboard then starts a fresh " +
    "state, and the unseen-look counts are kept in the loop history.";

  function listWith(note: string | null | undefined) {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/loops`, ({ request }) =>
        signedJson(
          request,
          note === undefined ? { loops: FIXTURE_ROWS } : { loops: FIXTURE_ROWS, state_note: note },
        ),
      ),
    );
  }

  it("shows the backend's sentence above the list while the state can't be read", async () => {
    listWith(NOTE);
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    const line = screen.getByText(NOTE);
    expect(line).toHaveAttribute("role", "status");
    // no loop can start: every New loop is off, the top one and each task card's (also a card whose repo matched
    // none of the options), and each points to the line
    const buttons = screen.getAllByRole("button", { name: "New loop" });
    expect(buttons.length).toBeGreaterThan(1);
    const top = buttons[0] as HTMLElement;
    expect(top).toHaveAccessibleDescription(NOTE);
    for (const button of buttons) {
      expect(button).toBeDisabled();
      expect(button.getAttribute("aria-describedby")?.split(" ")).toContain(line.id);
    }
    expect(line.compareDocumentPosition(screen.getByRole("list", { name: "Loops" }))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
  });

  it.each([
    ["null", null],
    ["left out (an older backend)", undefined],
  ])("shows no line when the note is %s", async (_name, note) => {
    listWith(note);
    renderApp(<LoopsSection />);
    await screen.findByRole("list", { name: "Loops" });
    expect(screen.queryByText(/loop state file/)).toBeNull();
    for (const button of screen.getAllByRole("button", { name: "New loop" })) expect(button).toBeEnabled();
  });

  it("the options carrying the collector's refusal (the line plus 'Nothing was started.') still parse", () => {
    const refusal = `${NOTE} Nothing was started.`;
    const base = optionsBody();
    const parsed = loopOptionsSchema.safeParse({
      ...base,
      repos: base.repos.map((r) => ({ ...r, problem: refusal })),
    });
    expect(parsed.success).toBe(true);
  });

  it("an empty note is a bad answer, never an empty line", async () => {
    listWith("");
    renderApp(<LoopsSection />);
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Loops" })).toBeNull();
    expect(takeConsoleCalls()).toEqual([
      "console.warn: Unexpected response from /api/agents/loops?privacy=off: state_note: too_small",
    ]);
  });
});
