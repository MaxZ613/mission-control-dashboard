/**
 * 5.2 RW: WU's hold moved into the data hook, so every reader of the live board (the Agents page, the grid layout's
 * Agents widget) and the sidebar's signals (badge, title, taskbar dot) hold steady through a warm-up, and the header
 * says "still loading" or "Stale", never both. The replay is WU's shape (a full board, then half-read "late" answers that
 * grow, reorder and empty, then a full one), with realistic noise: a parent with a subagent, a waiting run, idle runs, a
 * reader that mounts mid-warm-up, and a failed refresh. Shape only, never real content.
 */
import { act, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { useEffect, useState } from "react";
import { beforeEach, describe, expect, it } from "vitest";
import { useAttentionSignals } from "@/alerts/attentionSignals";
import { type AgentRun, type AgentsAttention, type AgentsLive, WARMUP_LOADING_TEXT } from "@/api/agents";
import { useSettings } from "@/settings";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";
import { agentsHandlers, attentionBody, attentionItem, liveBody, run, signedJson } from "@/test/agents";
import { server } from "@/test/server";
import { boardMeta, sayOnce } from "@/widgets/agents-status";
import { Panel, PanelView } from "@/widgets/Panel";
import { getWidget } from "@/widgets/registry";
import type { WidgetDefinition } from "@/widgets/types";
import { STILL_LOADING_TEXT } from "./steadyLive";
import { useSource, type Source } from "./useSource";

const id = (n: number) => `0a1b2c3d-0000-4000-8000-${n.toString(16).padStart(12, "0")}`;
const row = (n: number, pill: AgentRun["pill"] = "working", children: AgentRun[] = []) =>
  run({
    run_id: id(n),
    project: `Proj${String(n)}`,
    pill,
    status: pill === "waiting" ? "waiting_approval" : pill,
    children,
  });
const late = (runs: AgentRun[]): AgentsLive => ({ ...liveBody(runs), warmup: "late", partial: true });
const BEFORE = () => liveBody([row(1, "working", [row(101)]), row(2, "waiting"), row(3, "idle")]);
const needs = (n: number) =>
  Array.from({ length: n }, (_, i) => attentionItem({ run_id: id(200 + i), group_key: id(200 + i) }));
const lateAttention = (count: number): AgentsAttention =>
  attentionBody(needs(count), { warmup: "late", partial: true, alerts: [] });

let live: AgentsLive = BEFORE();
let attention: AgentsAttention = attentionBody(needs(2));
let failLive = false;

beforeEach(() => {
  resetStores();
  mockApi();
  useSettings.setState({ privacy: "off" });
  live = BEFORE();
  attention = attentionBody(needs(2));
  failLive = false;
  server.use(
    // (first: the earlier of one call's handlers wins)
    http.get("*/api/agents/live", ({ request }) =>
      failLive
        ? HttpResponse.json({ detail: { error: "busy" } }, { status: 503 })
        : signedJson(request, live),
    ),
    http.get("*/api/agents/attention", ({ request }) => signedJson(request, attention)),
    ...agentsHandlers({}),
  );
});

const statusWidget = () => getWidget("agents-status") as WidgetDefinition;

/** What the sidebar's signals say, on screen (the badge's number). */
function Signals() {
  const signals = useAttentionSignals();
  return <output aria-label="signals">{String(signals.needs)}</output>;
}

/** The grid's Agents widget and the sidebar's signals, side by side (as on the grid layout). */
function GridAndBadge() {
  return (
    <>
      <Panel definition={statusWidget()} privacy="off" size={{ w: 7, h: 6 }} />
      <Signals />
    </>
  );
}

type Harness = ReturnType<typeof renderApp>;
async function serve(harness: Harness, next: { live?: AgentsLive; attention?: AgentsAttention }) {
  if (next.live !== undefined) live = next.live;
  if (next.attention !== undefined) attention = next.attention;
  await act(async () => {
    await harness.data.queryClient.refetchQueries({
      predicate: (q) => q.queryKey[0] === "agents-live" || q.queryKey[0] === "agents-attention",
    });
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
}

const rows = (el: HTMLElement) =>
  [...el.querySelectorAll("[data-run-item]")].map((n) => n.getAttribute("data-run-item") ?? "");
const badge = () => screen.getByRole("status", { name: "signals" });
const card = () => screen.getByRole("region", { name: "Agents" });

describe("RW: the grid's Agents widget and the sidebar's signals hold through a warm-up (via useSource)", () => {
  it("half-read answers keep the last full board and count; the header says still loading; the full answer replaces both", async () => {
    const harness = renderApp(<GridAndBadge />);
    await waitFor(() => {
      expect(rows(card())).toEqual([id(1), id(2), id(3)]);
    });
    await waitFor(() => {
      expect(badge()).toHaveTextContent("2");
    });
    const seen: string[][] = [];
    for (const [l, a] of [
      [late([row(11)]), lateAttention(5)], // a phantom old run, a half-read count
      [late([row(11), row(12)]), lateAttention(0)],
      [late([]), lateAttention(7)], // an empty half-read board
      [late([row(3, "working"), row(1)]), lateAttention(1)], // real rows, out of order
    ] as const) {
      await serve(harness, { live: l, attention: a });
      seen.push(rows(card()));
      expect(badge()).toHaveTextContent("2"); // the badge holds the last full count
      expect(within(card()).getByText(`4 live · ${STILL_LOADING_TEXT}`)).toBeInTheDocument();
      expect(within(card()).queryByText("Stale")).not.toBeInTheDocument();
    }
    for (const s of seen) expect(s).toEqual([id(1), id(2), id(3)]);
    await serve(harness, {
      live: liveBody([row(1, "working", [row(101)]), row(2, "waiting"), row(4)]),
      attention: attentionBody(needs(1)),
    });
    expect(rows(card())).toEqual([id(1), id(2), id(4)]);
    expect(within(card()).getByText("4 live")).toBeInTheDocument();
    expect(badge()).toHaveTextContent("1");
  });

  it("the Needs attention widget's header count and the badge stay equal through a warm-up replay", async () => {
    // (planner, round 2: the Needs you card reads the same held attention answer as the badge, so they agree)
    const definition = getWidget("agents-attention") as WidgetDefinition;
    const harness = renderApp(
      <>
        <Panel definition={definition} privacy="off" size={{ w: 6, h: 6 }} />
        <Signals />
      </>,
    );
    const region = () => screen.getByRole("region", { name: definition.title });
    const header = () => {
      const meta = within(region()).queryByText(/^\d+ needs? you$/);
      return meta === null ? "0" : (/^\d+/.exec(meta.textContent)?.[0] ?? "?");
    };
    await waitFor(() => {
      expect(badge()).toHaveTextContent("2");
    });
    expect(header()).toBe("2");
    for (const a of [lateAttention(5), lateAttention(0), lateAttention(7), lateAttention(1)]) {
      await serve(harness, { attention: a });
      expect(header()).toBe(badge().textContent); // never one number in the card and another on the badge
      expect(badge()).toHaveTextContent("2"); // both hold the last full count
    }
    await serve(harness, { attention: attentionBody(needs(3)) });
    expect(badge()).toHaveTextContent("3");
    expect(header()).toBe("3");
  });

  it("a first load with only half-read answers: Loading in the widget and no badge number, until a full answer", async () => {
    live = late([row(11)]);
    attention = lateAttention(4);
    const harness = renderApp(<GridAndBadge />);
    await waitFor(() => {
      expect(harness.data.queryClient.getQueryState(["agents-live", "off"])?.status).toBe("success");
    });
    await serve(harness, { live: late([row(11), row(12)]), attention: lateAttention(3) });
    expect(within(card()).getByText(WARMUP_LOADING_TEXT)).toBeInTheDocument();
    expect(rows(card())).toEqual([]);
    expect(badge()).toHaveTextContent("0");
    await serve(harness, { live: BEFORE(), attention: attentionBody(needs(2)) });
    expect(rows(card())).toEqual([id(1), id(2), id(3)]);
    expect(badge()).toHaveTextContent("2");
  });

  it("a reader that mounts in the middle of a warm-up draws the same held board as the ones already there", async () => {
    function Late() {
      const source = useSource("agents-live");
      return (
        <output aria-label="late reader">{source.data?.groups.map((g) => g.root_run_id).join(",")}</output>
      );
    }
    function Both() {
      const [second, setSecond] = useState(false);
      return (
        <>
          <Panel definition={statusWidget()} privacy="off" size={{ w: 7, h: 6 }} />
          <button
            type="button"
            onClick={() => {
              setSecond(true);
            }}
          >
            add reader
          </button>
          {second && <Late />}
        </>
      );
    }
    const harness = renderApp(<Both />);
    await waitFor(() => {
      expect(rows(card())).toHaveLength(3); // (the grid draws families closed)
    });
    await serve(harness, { live: late([row(11)]) });
    act(() => {
      screen.getByRole("button", { name: "add reader" }).click();
    });
    expect(screen.getByRole("status", { name: "late reader" })).toHaveTextContent(
      [id(1), id(2), id(3)].join(","),
    );
  });

  it("the reply card's attention answer is never held: a new marker during a warm-up shows at once", async () => {
    let marker: string | null = null;
    function Marker() {
      const source = useSource("agents-attention", { raw: true }); // as DeskReplyCard reads it
      useEffect(() => {
        marker = source.data?.desk.reply?.id ?? null;
      });
      return null;
    }
    const harness = renderApp(
      <>
        <Signals />
        <Marker />
      </>,
    );
    await waitFor(() => {
      expect(badge()).toHaveTextContent("2");
    });
    const until = new Date(Date.now() + 100_000).toISOString();
    await serve(harness, {
      attention: {
        ...lateAttention(5),
        desk: { paired: true, recent: [], open: null, reply: { id: "d0123456789abcdef", until } },
      },
    });
    expect(marker).toBe("d0123456789abcdef");
    expect(badge()).toHaveTextContent("2"); // while the badge holds
  });

  it("a failed refresh while held: the Stale pill alone (with its reason), no still loading", async () => {
    const harness = renderApp(<GridAndBadge />);
    await waitFor(() => {
      expect(rows(card())).toHaveLength(3); // (the grid draws families closed)
    });
    await serve(harness, { live: late([row(11)]) });
    expect(within(card()).getByText(`4 live · ${STILL_LOADING_TEXT}`)).toBeInTheDocument();
    failLive = true;
    await act(async () => {
      await harness.data.queryClient.refetchQueries({ queryKey: ["agents-live"] }).catch(() => undefined);
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    await waitFor(() => {
      expect(within(card()).getByText("Stale")).toBeInTheDocument();
    });
    expect(within(card()).getByText("4 live")).toBeInTheDocument();
    expect(within(card()).queryByText(new RegExp(STILL_LOADING_TEXT))).not.toBeInTheDocument();
    expect(rows(card())).toEqual([id(1), id(2), id(3)]); // still the held board
  });
});

describe("RW: the header says it once (sayOnce, boardMeta)", () => {
  const src = (data: AgentsLive, over: Partial<Source<AgentsLive>> = {}): Source<AgentsLive> => ({
    status: "ok",
    data,
    stale: false,
    error: null,
    fetchedAt: data.generated_at,
    receivedAt: 1,
    version: null,
    ...over,
  });
  const header = (source: Source<AgentsLive>) => {
    renderApp(<PanelView definition={statusWidget()} source={source} privacy="off" size={{ w: 7, h: 6 }} />);
    const region = screen.getByRole("region", { name: "Agents" });
    return {
      mark: within(region).queryByText(new RegExp(STILL_LOADING_TEXT)) !== null,
      stale: within(region).queryByText("Stale") !== null,
    };
  };
  const partial = { ...BEFORE(), partial: true };

  it("partial and stale with no error (a board kept across a re-warm): still loading alone", () => {
    expect(header(src(partial, { stale: true }))).toEqual({ mark: true, stale: false });
  });
  it("partial and stale after a failed refresh: the Stale pill alone", () => {
    expect(header(src(partial, { stale: true, error: "unreachable" }))).toEqual({ mark: false, stale: true });
  });
  it("partial and fresh: still loading alone", () => {
    expect(header(src(partial))).toEqual({ mark: true, stale: false });
  });
  it("a full board that failed to refresh keeps its pill", () => {
    expect(header(src(BEFORE(), { stale: true, error: "timeout" }))).toEqual({ mark: false, stale: true });
  });
  it("past the hold's cap (a half-read board drawn as served): neither, the body's note says it", () => {
    expect(boardMeta(late([row(1)]))).toBe("1 live");
    const s = src(late([row(1)]), { stale: true });
    expect(sayOnce(s)).toBe(s);
  });
  it("sayOnce hands the same object back for the same source (no re-render loop)", () => {
    const s = src(partial, { stale: true });
    expect(sayOnce(s)).toBe(sayOnce(s));
    const fresh = src(partial);
    expect(sayOnce(fresh)).toBe(fresh);
  });
});
