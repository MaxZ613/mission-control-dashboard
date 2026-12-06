import { QueryClient } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import { markPath, markTask } from "@/api/deadlineActions";
import type { Deadlines } from "@/api/schemas";
import { takeConsoleCalls } from "@/test/console-guard";
import { server } from "@/test/server";
import { privateLeaks, renderWidget } from "../test-utils";
import { CLICK_GUARD_MS, NOTICE_MS, taskLabel } from "./Deadlines";
import def from "./index";

const BASE = "http://127.0.0.1:8000";
const body = loadCapture("ok").routes["/api/deadlines"]?.body as unknown as Deadlines;
const [ECHO, DELTA, , FOXTROT, CHARLIE, BRAVO, ALPHA] = body.tasks;
if (ECHO === undefined || DELTA === undefined || BRAVO === undefined || ALPHA === undefined)
  throw new Error("fixture has no tasks");
if (FOXTROT === undefined || CHARLIE === undefined) throw new Error("fixture has no tasks");

const items = () => within(screen.getByRole("list", { name: "Deadlines" })).getAllByRole("listitem");
const markButtons = () => screen.getAllByRole("button", { name: /^Mark .* complete$/ });

interface Calls {
  complete: string[];
  uncomplete: string[];
}
/** Handlers that answer with the same body minus (or plus) the flag. */
function answer(overrides: { complete?: () => Response; uncomplete?: () => Response } = {}): Calls {
  const calls: Calls = { complete: [], uncomplete: [] };
  server.use(
    http.post(`${BASE}/api/deadlines/:id/complete`, ({ params }) => {
      calls.complete.push(String(params["id"]));
      return overrides.complete?.() ?? HttpResponse.json(body);
    }),
    http.post(`${BASE}/api/deadlines/:id/uncomplete`, ({ params }) => {
      calls.uncomplete.push(String(params["id"]));
      return overrides.uncomplete?.() ?? HttpResponse.json(body);
    }),
  );
  return calls;
}
const failure = () =>
  HttpResponse.json({ detail: { message: "unknown task", error: null } }, { status: 404 });

afterEach(() => {
  vi.useRealTimers();
});

describe("deadlines: completed tasks are not listed", () => {
  it("filters state completed out of the list but the header still counts the open ones", () => {
    renderWidget(def, { state: "ok", data: body });
    expect(items()).toHaveLength(6);
    expect(screen.queryByText(/Foxtrot/)).not.toBeInTheDocument();
    expect(screen.getByText("6 open")).toBeInTheDocument();
  });

  it("shows the existing empty state when every task is completed", () => {
    const allDone: Deadlines = {
      ...body,
      tasks: body.tasks.map((t) => ({ ...t, state: "completed", status: "completed", completed: true })),
    };
    renderWidget(def, { state: "ok", data: allDone });
    expect(screen.getByText("No deadlines")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Deadlines" })).not.toBeInTheDocument();
  });
});

describe("deadlines: the Mark complete button", () => {
  it("is on pending, active and grace rows only (not on a broken date range)", () => {
    renderWidget(def, { state: "ok", data: body });
    const names = markButtons().map((b) => b.getAttribute("aria-label"));
    expect(names).toEqual([
      "Mark Demo Secret Task Echo complete",
      "Mark Demo Secret Task Delta complete",
      "Mark Demo Secret Task Charlie complete",
      "Mark Demo Secret Task Bravo complete",
      "Mark Demo Secret Task Alpha complete",
    ]); // Golf is invalid_range, Foxtrot is completed
  });

  it("is named by the row title's privacy level: name, then alias, then a plain position", () => {
    expect(taskLabel(ECHO, "off", 1)).toBe("Demo Secret Task Echo");
    expect(taskLabel(ECHO, "semi", 1)).toBe("DemoAlias-E");
    expect(taskLabel({ ...ECHO, alias: "" }, "semi", 3)).toBe("task 3");
    expect(taskLabel(ECHO, "full", 2)).toBe("task 2");
  });

  it("leaks no name at semi and neither name nor alias at full, in any attribute", () => {
    const names = body.tasks.map((t) => t.name);
    const aliases = body.tasks.map((t) => t.alias);
    const semi = renderWidget(def, { state: "ok", data: body }, "semi");
    expect(privateLeaks(names)).toEqual([]);
    expect(screen.getByRole("button", { name: "Mark DemoAlias-E complete" })).toBeInTheDocument();
    semi.unmount();
    renderWidget(def, { state: "ok", data: body }, "full");
    expect(privateLeaks([...names, ...aliases])).toEqual([]);
    expect(screen.getByRole("button", { name: "Mark task 1 complete" })).toBeInTheDocument();
  });
});

describe("deadlines: marking a task complete", () => {
  it("sends the request with the task's id, removes the row at once and shows the Undo bar", async () => {
    const calls = answer();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    expect(
      within(screen.getByRole("list", { name: "Deadlines" })).queryByText(/Task Bravo/),
    ).not.toBeInTheDocument(); // gone before the answer
    expect(items()).toHaveLength(5);
    await waitFor(() => {
      expect(calls.complete).toEqual([BRAVO.id]);
    });
    const bar = screen.getByRole("status");
    expect(within(bar).getByText("Task completed")).toBeInTheDocument();
    expect(within(bar).getByText(/Demo Secret Task Bravo/)).toBeInTheDocument();
    expect(
      within(bar).getByRole("button", { name: "Undo completing Demo Secret Task Bravo" }),
    ).toBeInTheDocument();
    expect(calls.uncomplete).toEqual([]);
  });

  it("Undo sends uncomplete and the row comes back", async () => {
    const calls = answer();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    await user.click(screen.getByRole("button", { name: /^Undo completing/ }));
    expect(screen.getByText(/Task Bravo/)).toBeInTheDocument();
    expect(items()).toHaveLength(6);
    await waitFor(() => {
      expect(calls.uncomplete).toEqual([BRAVO.id]);
    });
    expect(screen.queryByRole("button", { name: /^Undo/ })).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  it("the Undo bar goes away by itself after 6 seconds, and the task stays completed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup({ advanceTimers: (ms) => vi.advanceTimersByTime(ms) });
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    expect(screen.getByRole("button", { name: /^Undo/ })).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(NOTICE_MS - 100);
    });
    expect(screen.getByRole("button", { name: /^Undo/ })).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(200);
    });
    expect(screen.queryByRole("button", { name: /^Undo/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/Task Bravo/)).not.toBeInTheDocument();
  });

  it("a second completion replaces the bar and restarts its clock", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup({ advanceTimers: (ms) => vi.advanceTimersByTime(ms) });
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    act(() => {
      vi.advanceTimersByTime(CLICK_GUARD_MS + 50);
    });
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Alpha complete" }));
    expect(screen.getAllByRole("button", { name: /^Undo/ })).toHaveLength(1);
    expect(
      screen.getByRole("button", { name: "Undo completing Demo Secret Task Alpha" }),
    ).toBeInTheDocument();
    expect(items()).toHaveLength(4);
  });

  it("a failed call brings the row back and shows a short error", async () => {
    const calls = answer({ complete: failure });
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't mark it complete. Try again.");
    expect(screen.getByText(/Task Bravo/)).toBeInTheDocument();
    expect(items()).toHaveLength(6);
    expect(calls.complete).toEqual([BRAVO.id]);
    expect(screen.queryByRole("button", { name: /^Undo/ })).not.toBeInTheDocument();
  });

  it("an unreachable backend is a failure too", async () => {
    server.use(http.post(`${BASE}/api/deadlines/:id/complete`, () => HttpResponse.error()));
    renderWidget(def, { state: "ok", data: body });
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(items()).toHaveLength(6);
  });

  it("a failed Undo hides the task again and says so", async () => {
    answer({ uncomplete: failure });
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    await user.click(screen.getByRole("button", { name: /^Undo completing/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn't undo. The task is still complete.");
    expect(screen.queryByText(/Task Bravo/)).not.toBeInTheDocument();
  });

  it("the error note also goes away after 6 seconds", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    answer({ complete: failure });
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup({ advanceTimers: (ms) => vi.advanceTimersByTime(ms) });
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(NOTICE_MS + 100);
    });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("completing the last open task leaves the empty state and the Undo bar", async () => {
    answer();
    const one: Deadlines = { ...body, tasks: [BRAVO] };
    renderWidget(def, { state: "ok", data: one });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    expect(screen.getByText("No deadlines")).toBeInTheDocument();
    const undo = screen.getByRole("button", { name: /^Undo/ });
    expect(undo).toHaveFocus(); // no row left to take the focus
    await user.click(undo);
    expect(screen.getByText(/Task Bravo/)).toBeInTheDocument();
  });

  it("the request goes to the encoded path and the Undo bar masks the name by privacy level", async () => {
    answer();
    renderWidget(def, { state: "ok", data: body }, "semi");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Mark DemoAlias-B complete" }));
    const bar = screen.getByRole("status");
    expect(privateLeaks(body.tasks.map((t) => t.name))).toEqual([]);
    expect(within(bar).getByText("DemoAlias-B")).toBeInTheDocument(); // the alias, as the row showed
    expect(within(bar).getByRole("button", { name: "Undo completing DemoAlias-B" })).toBeInTheDocument();
  });

  it("at full privacy the bar shows no name and no alias, and the buttons say 'task N'", async () => {
    answer();
    renderWidget(def, { state: "ok", data: body }, "full");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Mark task 4 complete" })); // Bravo
    const everything = body.tasks.flatMap((t) => [t.name, t.alias]);
    expect(privateLeaks(everything)).toEqual([]);
    const bar = screen.getByRole("status");
    expect(within(bar).getByRole("img", { name: "hidden" })).toBeInTheDocument();
    expect(within(bar).getByRole("button", { name: "Undo completing task 4" })).toBeInTheDocument();
  });
});

describe("deadlines: double clicks, ordering and privacy changes", () => {
  it("a second click right after a completion is ignored (the next row slides under the pointer)", async () => {
    const calls = answer();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Alpha complete" }));
    expect(items()).toHaveLength(5); // only Bravo left the list
    await waitFor(() => {
      expect(calls.complete).toEqual([BRAVO.id]);
    });
  });

  it("a completion right after an Undo is not ignored: the Undo ends the guard (A8)", async () => {
    const calls = answer();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    await user.click(screen.getByRole("button", { name: /^Undo completing/ }));
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Alpha complete" }));
    expect(
      screen.getByRole("button", { name: "Undo completing Demo Secret Task Alpha" }),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(calls.complete).toEqual([BRAVO.id, ALPHA.id]);
    });
  });

  it("an Undo clicked while the completion is still in flight is sent after it, not alongside", async () => {
    const order: string[] = [];
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post(`${BASE}/api/deadlines/:id/complete`, async () => {
        order.push("complete-start");
        await gate;
        order.push("complete-end");
        return HttpResponse.json(body);
      }),
      http.post(`${BASE}/api/deadlines/:id/uncomplete`, () => {
        order.push("uncomplete");
        return HttpResponse.json(body);
      }),
    );
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" }));
    await user.click(screen.getByRole("button", { name: /^Undo completing/ }));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(order).toEqual(["complete-start"]); // the Undo is waiting its turn
    release();
    await waitFor(() => {
      expect(order).toEqual(["complete-start", "complete-end", "uncomplete"]);
    });
  });
});

describe("deadlines: focus after the row disappears", () => {
  it("moves to the next row's Mark complete button", async () => {
    answer();
    renderWidget(def, { state: "ok", data: body });
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Mark Demo Secret Task Delta complete" }));
    expect(screen.getByRole("button", { name: "Mark Demo Secret Task Charlie complete" })).toHaveFocus();
  });

  it("moves to the previous row's button when the last row was completed", async () => {
    answer();
    renderWidget(def, { state: "ok", data: body });
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Mark Demo Secret Task Alpha complete" }));
    expect(screen.getByRole("button", { name: "Mark Demo Secret Task Bravo complete" })).toHaveFocus();
  });

  it("by keyboard: Enter on the button completes and focus carries on", async () => {
    answer();
    renderWidget(def, { state: "ok", data: body });
    const user = userEvent.setup();
    screen.getByRole("button", { name: "Mark Demo Secret Task Echo complete" }).focus();
    await user.keyboard("{Enter}");
    expect(screen.getByRole("button", { name: "Mark Demo Secret Task Delta complete" })).toHaveFocus();
  });
});

describe("markTask and its path", () => {
  it("encodes the id and picks the verb", () => {
    expect(markPath("abc-2", true)).toBe("/api/deadlines/abc-2/complete");
    expect(markPath("a/b c", false)).toBe("/api/deadlines/a%2Fb%20c/uncomplete");
  });

  it("puts the answer into the polled deadlines query", async () => {
    const fresh: Deadlines = { ...body, tasks: body.tasks.filter((t) => t.id !== BRAVO.id) };
    server.use(http.post(`${BASE}/api/deadlines/${BRAVO.id}/complete`, () => HttpResponse.json(fresh)));
    const client = new QueryClient();
    client.setQueryData(["deadlines"], body);
    const result = await markTask(client, BRAVO.id, true);
    expect(result.tasks).toHaveLength(6);
    expect(client.getQueryData<Deadlines>(["deadlines"])?.tasks).toHaveLength(6);
  });

  it("leaves the query alone and rejects when the call fails", async () => {
    server.use(http.post(`${BASE}/api/deadlines/x/uncomplete`, failure));
    const client = new QueryClient();
    client.setQueryData(["deadlines"], body);
    await expect(markTask(client, "x", false)).rejects.toMatchObject({
      status: 404,
      message: "unknown task",
    });
    expect(client.getQueryData<Deadlines>(["deadlines"])).toBe(body);
  });

  it("rejects a body that is not deadlines without touching the query (and reports it once)", async () => {
    server.use(http.post(`${BASE}/api/deadlines/y/complete`, () => HttpResponse.json({ nope: 1 })));
    const client = new QueryClient();
    client.setQueryData(["deadlines"], body);
    await expect(markTask(client, "y", true)).rejects.toMatchObject({ error: "unexpected response" });
    expect(client.getQueryData<Deadlines>(["deadlines"])).toBe(body);
    takeConsoleCalls(); // the dev-only schema warning is expected here
  });
});
