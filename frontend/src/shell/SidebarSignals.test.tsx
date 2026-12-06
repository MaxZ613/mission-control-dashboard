import type { Image } from "@tauri-apps/api/image";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { APP_TITLE } from "@/alerts/attentionSignals";
import { createWindowSignals, setWindowSignals } from "@/alerts/taskbar";
import {
  AGENTS_BASE,
  agentsHandlers,
  attentionItem,
  b4AttentionBody,
  launchesBody,
  launchRequest,
  stuckItem,
  yourTurnItem,
} from "@/test/agents";
import { server } from "@/test/server";
import { Shell } from "./Shell";
import { BASE, mockApi, renderApp, resetStores, stubMedia, unstubMedia } from "./test-utils";

// SS: the Agents entry's amber chip and lavender dot, the window title and the taskbar dot, all from the one attention
// answer the sidebar already polls (plus the launch requests waiting on Hello, as the chip always counted).

/** What the stubbed Tauri window was asked, in order. */
let asked: string[] = [];
const page = { title: APP_TITLE };

beforeEach(() => {
  resetStores();
  mockApi();
  asked = [];
  page.title = APP_TITLE;
  setWindowSignals(
    createWindowSignals({
      tauri: () => true,
      window: () => ({
        setOverlayIcon: (icon?: Image) => {
          asked.push(`overlay:${icon === undefined ? "none" : (icon as unknown as { dot: string }).dot}`);
          return Promise.resolve();
        },
        setTitle: (title) => {
          asked.push(`title:${title}`);
          return Promise.resolve();
        },
      }),
      icon: (signal) =>
        Promise.resolve({ dot: signal === "needs" ? "amber" : "lavender" } as unknown as Image),
      document: () => page,
    }),
  );
});
afterEach(() => {
  unstubMedia();
  setWindowSignals(undefined);
});

const nav = () => screen.getByRole("navigation", { name: "Main" });
const finished = (n: number) =>
  Array.from({ length: n }, (_, i) => yourTurnItem({ run_id: `r-done-${String(i)}` }));

describe("the Agents entry", () => {
  it("needs you: an amber chip with the count, named with it", async () => {
    server.use(
      ...agentsHandlers({
        attention: b4AttentionBody([attentionItem()], finished(2), [stuckItem()]),
      }),
    );
    renderApp(<Shell />);
    const entry = await within(nav()).findByRole("button", { name: "Agents, 2 need attention" });
    expect(within(entry).getByTestId("agents-badge")).toHaveTextContent("2");
    // a finished turn is not counted, and the dot does not show beside a count
    expect(within(entry).queryByTestId("agents-turn-dot")).not.toBeInTheDocument();
  });

  it("only a finished turn: a lavender dot with no number, named 'Agents, N finished'", async () => {
    server.use(...agentsHandlers({ attention: b4AttentionBody([], finished(2), []) }));
    renderApp(<Shell />);
    const entry = await within(nav()).findByRole("button", { name: "Agents, 2 finished" });
    expect(within(entry).getByTestId("agents-turn-dot")).toBeEmptyDOMElement();
    expect(within(entry).queryByTestId("agents-badge")).not.toBeInTheDocument();
  });

  it("one finished: 'Agents, 1 finished'", async () => {
    server.use(...agentsHandlers({ attention: b4AttentionBody([], finished(1), []) }));
    renderApp(<Shell />);
    expect(await within(nav()).findByRole("button", { name: "Agents, 1 finished" })).toBeInTheDocument();
  });

  it("neither: plain 'Agents', no chip, no dot", async () => {
    server.use(...agentsHandlers({ attention: b4AttentionBody([], [], []) }));
    renderApp(<Shell />);
    await waitFor(() => {
      expect(page.title).toBe(APP_TITLE);
    });
    const entry = within(nav()).getByRole("button", { name: "Agents" });
    expect(within(entry).queryByTestId("agents-badge")).not.toBeInTheDocument();
    expect(within(entry).queryByTestId("agents-turn-dot")).not.toBeInTheDocument();
  });

  it.each([
    ["needs you", b4AttentionBody([attentionItem()], [], []), "Agents, 1 needs attention", "agents-badge"],
    ["finished only", b4AttentionBody([], finished(3), []), "Agents, 3 finished", "agents-turn-dot"],
  ])(
    "collapsed sidebar, %s: the same chip or dot, and the same name on the button",
    async (_, body, name, testId) => {
      stubMedia(["(max-width: 1100px)"]);
      server.use(...agentsHandlers({ attention: body }));
      renderApp(<Shell />);
      const entry = await within(nav()).findByRole("button", { name });
      expect(within(entry).getByTestId(testId)).toBeInTheDocument();
    },
  );

  it("top bar (phone width): the menu entry says the same", async () => {
    stubMedia(["(max-width: 720px)", "(max-width: 1100px)"]);
    server.use(...agentsHandlers({ attention: b4AttentionBody([], finished(2), []) }));
    renderApp(<Shell />);
    await waitFor(() => {
      expect(asked).toContain("overlay:lavender");
    });
    await userEvent.setup().click(screen.getByRole("button", { name: "Menu" }));
    expect(await screen.findByRole("menuitem", { name: "Agents (2 finished)" })).toBeInTheDocument();
  });
});

describe("the sidebar, the window title and the taskbar dot agree (one fixture)", () => {
  it("needs you: chip 2, '(2) Mission Control', the amber dot", async () => {
    server.use(
      ...agentsHandlers({
        attention: b4AttentionBody([attentionItem()], finished(4), []),
        launches: launchesBody({ requests: [launchRequest()] }),
      }),
    );
    renderApp(<Shell />);
    const entry = await within(nav()).findByRole("button", { name: "Agents, 2 need attention" });
    expect(within(entry).getByTestId("agents-badge")).toHaveTextContent("2");
    // the attention answer may land before the launches one (a "(1)" title first, as the chip shows 1 first): the dot is
    // set once, and the title ends on the same count as the chip
    await waitFor(() => {
      expect(asked.at(-1)).toBe("title:(2) Mission Control");
    });
    // the first render clears whatever a reloaded page left (review finding 1), then the dot is set once
    expect(asked.filter((call) => call.startsWith("overlay:"))).toEqual(["overlay:none", "overlay:amber"]);
    expect(page.title).toBe("(2) Mission Control");
  });

  it("only a finished turn: the dot, a plain title, the lavender dot", async () => {
    server.use(...agentsHandlers({ attention: b4AttentionBody([], finished(2), []) }));
    renderApp(<Shell />);
    await within(nav()).findByRole("button", { name: "Agents, 2 finished" });
    await waitFor(() => {
      expect(asked).toEqual(["overlay:none", "title:Mission Control", "overlay:lavender"]);
    });
    expect(page.title).toBe(APP_TITLE);
  });

  it("an unverified answer shows nothing anywhere (a squatter cannot fake a count)", async () => {
    server.use(
      ...agentsHandlers({
        attention: b4AttentionBody([attentionItem()], finished(1), []),
        tamper: "wrong-proof",
      }),
    );
    renderApp(<Shell />);
    await within(nav()).findByRole("button", { name: "Agents" });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(screen.queryByTestId("agents-badge")).not.toBeInTheDocument();
    expect(screen.queryByTestId("agents-turn-dot")).not.toBeInTheDocument();
    // only the start-up clear (review finding 1): nothing the answer said
    expect(asked).toEqual(["overlay:none", "title:Mission Control"]);
    expect(page.title).toBe(APP_TITLE);
  });
});

/** Refetches the attention answer now (its poll is 15 s). */
async function nextAnswer(view: ReturnType<typeof renderApp>) {
  await act(() =>
    view.data.queryClient.refetchQueries({ predicate: (query) => query.queryKey[0] === "agents-attention" }),
  );
}

describe("over time, through the sidebar (review finding 8)", () => {
  it("needs, then only a finished turn, then nothing: chip, dot and title follow, and the overlay ends cleared", async () => {
    server.use(...agentsHandlers({ attention: b4AttentionBody([attentionItem()], finished(1), []) }));
    const view = renderApp(<Shell />);
    const entry = await within(nav()).findByRole("button", { name: "Agents, 1 needs attention" });
    await waitFor(() => {
      expect(asked.at(-1)).toBe("title:(1) Mission Control");
    });

    server.use(...agentsHandlers({ attention: b4AttentionBody([], finished(1), []) }));
    await nextAnswer(view);
    await within(nav()).findByRole("button", { name: "Agents, 1 finished" });
    expect(within(entry).getByTestId("agents-turn-dot")).toBeInTheDocument();
    await waitFor(() => {
      expect(page.title).toBe(APP_TITLE);
    });

    server.use(...agentsHandlers({ attention: b4AttentionBody([], [], []) }));
    await nextAnswer(view);
    await within(nav()).findByRole("button", { name: "Agents" });
    await waitFor(() => {
      expect(asked.filter((call) => call.startsWith("overlay:")).at(-1)).toBe("overlay:none");
    });
    expect(asked.filter((call) => call.startsWith("overlay:"))).toEqual([
      "overlay:none",
      "overlay:amber",
      "overlay:lavender",
      "overlay:none",
    ]);
    expect(asked.filter((call) => call.startsWith("title:"))).toEqual([
      "title:Mission Control",
      "title:(1) Mission Control",
      "title:Mission Control",
    ]);
  });

  it("a stale answer while the backend is down: the taskbar and the title show nothing, the chip keeps its count", async () => {
    server.use(...agentsHandlers({ attention: b4AttentionBody([attentionItem()], [], []) }));
    const view = renderApp(<Shell />);
    await within(nav()).findByRole("button", { name: "Agents, 1 needs attention" });
    await waitFor(() => {
      expect(asked.at(-1)).toBe("title:(1) Mission Control");
    });

    server.use(
      http.get(`${BASE}/api/health`, () => HttpResponse.error()),
      http.get(`${AGENTS_BASE}/api/agents/attention`, () => HttpResponse.error()),
    );
    act(() => {
      view.source().fail({ closed: true });
    });
    await act(() =>
      view.data.queryClient.refetchQueries({ predicate: (query) => query.queryKey[0] === "health" }),
    );
    await nextAnswer(view);
    await screen.findByRole("alert"); // the backend banner is up
    await waitFor(() => {
      expect(asked.slice(-2)).toEqual(["overlay:none", "title:Mission Control"]);
    });
    expect(page.title).toBe(APP_TITLE);
    expect(within(nav()).getByTestId("agents-badge")).toHaveTextContent("1");
  });
});
