import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  agentsAttentionSchema,
  type AgentsAttention,
  type DeskEntry,
  type HelloGateAction,
} from "@/api/agents";
import { HELLO_GATE_PURPOSE } from "@/security/helloGate";
import { setPresenceSigner } from "@/security/presenceSigner";
import { DEFAULT_SETTINGS, useSettings } from "@/settings";
import { AGENTS_BASE, attentionBody, signedJson } from "@/test/agents";
import { expectedText, helloSigner, preparedFor, PROOF, type SignCall } from "@/test/helloGate";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import {
  DESK_HELLO,
  DESK_TITLE,
  DeskSettings,
  NO_COMMANDS_TEXT,
  PAIRED_TEXT,
  UNPAIRED_TEXT,
} from "./DeskSettings";
import {
  commandText,
  deskRunNow,
  openToAct,
  pendingDeskRun,
  resultText,
  useDeskOpen,
  useDeskOpenRequests,
} from "./desk";
import { useAlertHighlight } from "./highlight";

/* 5.2 CM: the desk in the app. Pairing is a signed settings change (the collector makes or removes the key, which
 * never reaches the app); the recent commands and the `open` request come on the attention answer. */

const RUN = "11111111-1111-4111-8111-111111111111";

let sent: unknown[] = [];
let prepares: HelloGateAction[] = [];
let signCalls: SignCall[] = [];
let answer: AgentsAttention = attentionBody([]);

/** 5.2 AS: the Hello stand-in for this test (its outcome), and what it was asked to sign. */
function useHello(outcome: Parameters<typeof helloSigner>[0] = "ok") {
  const { signer, calls } = helloSigner(outcome);
  setPresenceSigner(signer);
  signCalls = calls;
}

afterEach(() => {
  setPresenceSigner(null);
});

function entry(overrides: Partial<DeskEntry> = {}): DeskEntry {
  return {
    at: "2026-12-01T09:05:00.000Z",
    id: "d0123456789abcdef",
    source: "voice",
    command: "snooze",
    minutes: 15,
    status: "needs_you",
    kind: "claude",
    result: "done",
    reason: "done",
    count: 1,
    length: null,
    ...overrides,
  };
}

beforeEach(() => {
  sent = [];
  prepares = [];
  answer = attentionBody([]);
  useHello("ok");
  useSettings.setState({ ...DEFAULT_SETTINGS, privacy: "off" });
  useDeskOpen.setState({ request: null });
  useAlertHighlight.getState().clear();
  server.use(
    http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
      const change = (await request.clone().json()) as { desk?: string; hello_prepare?: HelloGateAction };
      if (change.hello_prepare !== undefined) {
        prepares.push(change.hello_prepare);
        return signedJson(request, preparedFor(change.hello_prepare));
      }
      sent.push(change);
      if (change.desk === "pair") answer = { ...answer, desk: { ...answer.desk, paired: true } };
      if (change.desk === "unpair") answer = { ...answer, desk: { ...answer.desk, paired: false } };
      return signedJson(request, { ok: true, titles: null, labels: null, hidden: null, purged: null });
    }),
    http.get(`${AGENTS_BASE}/api/agents/attention`, ({ request }) => signedJson(request, answer)),
  );
});

describe("CM: the Desk card", () => {
  it("pairs the desk after Windows Hello, then shows it paired and offers Unpair (Hello again)", async () => {
    renderWithData(<DeskSettings />);
    expect(await screen.findByText(UNPAIRED_TEXT)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: DESK_TITLE })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Unpair" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Pair the desk" }));
    const dialog = await screen.findByRole("dialog", { name: DESK_HELLO.pair.title });
    expect(dialog).toHaveTextContent("Windows Hello asks you to confirm this.");
    expect(sent).toEqual([]); // nothing asked or sent before the user approves
    await userEvent.click(within(dialog).getByRole("button", { name: DESK_HELLO.pair.button }));
    expect(await screen.findByText(PAIRED_TEXT)).toBeInTheDocument();
    expect(prepares).toEqual(["desk_pair"]);
    expect(signCalls).toEqual([
      { purpose: HELLO_GATE_PURPOSE, text: await expectedText(preparedFor("desk_pair")) },
    ]);
    expect(sent).toEqual([{ desk: "pair", hello: PROOF }]);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Pair again" })).toBeInTheDocument();
    expect(screen.getByText(NO_COMMANDS_TEXT)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Unpair" }));
    const unpair = await screen.findByRole("dialog", { name: DESK_HELLO.unpair.title });
    await userEvent.click(within(unpair).getByRole("button", { name: DESK_HELLO.unpair.button }));
    expect(await screen.findByText(UNPAIRED_TEXT)).toBeInTheDocument();
    expect(prepares).toEqual(["desk_pair", "desk_unpair"]);
    expect(sent).toEqual([
      { desk: "pair", hello: PROOF },
      { desk: "unpair", hello: PROOF },
    ]);
  });

  it("Cancel in the Hello step asks nothing and leaves the desk unpaired", async () => {
    renderWithData(<DeskSettings />);
    await screen.findByText(UNPAIRED_TEXT);
    await userEvent.click(screen.getByRole("button", { name: "Pair the desk" }));
    const dialog = await screen.findByRole("dialog", { name: DESK_HELLO.pair.title });
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(prepares).toEqual([]);
    expect(signCalls).toEqual([]);
    expect(sent).toEqual([]);
    expect(screen.getByText(UNPAIRED_TEXT)).toBeInTheDocument();
  });

  it("a Hello no leaves the desk as it was and says so; unpairing refused keeps it paired", async () => {
    useHello("cancelled");
    renderWithData(<DeskSettings />);
    await screen.findByText(UNPAIRED_TEXT);
    await userEvent.click(screen.getByRole("button", { name: "Pair the desk" }));
    const dialog = await screen.findByRole("dialog", { name: DESK_HELLO.pair.title });
    await userEvent.click(within(dialog).getByRole("button", { name: DESK_HELLO.pair.button }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(DESK_HELLO.pair.refused);
    expect(sent).toEqual([]);
    expect(screen.getByText(UNPAIRED_TEXT)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));

    answer = { ...answer, desk: { ...answer.desk, paired: true } };
    renderWithData(<DeskSettings />);
    await userEvent.click(await screen.findByRole("button", { name: "Unpair" }));
    const unpair = await screen.findByRole("dialog", { name: DESK_HELLO.unpair.title });
    await userEvent.click(within(unpair).getByRole("button", { name: DESK_HELLO.unpair.button }));
    expect(await within(unpair).findByRole("alert")).toHaveTextContent("The desk is still paired.");
    expect(sent).toEqual([]);
  });

  it("refuses to ask Hello for a summary that is not this move's, and a refused answer says so", async () => {
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
        const change = (await request.clone().json()) as { hello_prepare?: HelloGateAction };
        if (change.hello_prepare !== undefined)
          return signedJson(request, preparedFor(change.hello_prepare, { summary: "Wipe everything." }));
        sent.push(change);
        return signedJson(request, { ok: true, titles: null, labels: null, hidden: null, purged: null });
      }),
    );
    renderWithData(<DeskSettings />);
    await screen.findByText(UNPAIRED_TEXT);
    await userEvent.click(screen.getByRole("button", { name: "Pair the desk" }));
    const dialog = await screen.findByRole("dialog", { name: DESK_HELLO.pair.title });
    await userEvent.click(within(dialog).getByRole("button", { name: DESK_HELLO.pair.button }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "asked Windows Hello to approve something else",
    );
    expect(signCalls).toEqual([]);
    expect(sent).toEqual([]);

    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
        const change = (await request.clone().json()) as { hello_prepare?: HelloGateAction };
        if (change.hello_prepare !== undefined) return signedJson(request, preparedFor(change.hello_prepare));
        return signedJson(
          request,
          { detail: { error: "proof refused", message: "The Windows Hello proof was not accepted." } },
          403,
        );
      }),
    );
    await userEvent.click(within(dialog).getByRole("button", { name: DESK_HELLO.pair.button }));
    await waitFor(() => {
      expect(within(dialog).getByRole("alert")).toHaveTextContent("Windows Hello's answer was not accepted.");
    });
    expect(screen.getByText(UNPAIRED_TEXT)).toBeInTheDocument();
  });

  it("lists the recent commands newest first in plain words, never a run's name", async () => {
    answer = attentionBody([], {
      desk: {
        paired: true,
        open: null,
        reply: null,
        recent: [
          entry({ command: "undo", minutes: null, result: "refused", reason: "too_late" }),
          entry({ command: "focus", minutes: null, source: "gesture", reason: "done" }),
          entry({ command: "seen", minutes: null, result: "nothing", reason: "no_change" }),
          entry(),
        ],
      },
    });
    renderWithData(<DeskSettings />);
    const list = await screen.findByRole("list", { name: "Recent desk commands, newest first" });
    const rows = within(list)
      .getAllByRole("listitem")
      .map((li) => li.textContent);
    expect(rows).toHaveLength(4);
    expect(rows[0]).toContain("Undo");
    expect(rows[0]).toContain("refused: too late to undo");
    expect(rows[1]).toContain("Focus until turned off");
    expect(rows[1]).toContain("gesture");
    expect(rows[2]).toContain("nothing: nothing to change");
    expect(rows[3]).toContain("Snooze 15 min");
    expect(rows[3]).toContain("done");
  });

  it("says plainly when the collector is down, and changes nothing", async () => {
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, ({ request }) =>
        signedJson(
          request,
          { detail: { error: "collector down", message: "the collector is not running" } },
          503,
        ),
      ),
    );
    renderWithData(<DeskSettings />);
    await screen.findByText(UNPAIRED_TEXT); // (the button waits for the first answer)
    await userEvent.click(screen.getByRole("button", { name: "Pair the desk" }));
    const dialog = await screen.findByRole("dialog", { name: DESK_HELLO.pair.title });
    await userEvent.click(within(dialog).getByRole("button", { name: DESK_HELLO.pair.button }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("The collector is not running");
    expect(signCalls).toEqual([]); // the prepare failed: Hello was never asked
    expect(screen.getByText(UNPAIRED_TEXT)).toBeInTheDocument();
  });
});

describe("CM: the attention answer's desk", () => {
  it("an older server sends none: not paired; a malformed entry is dropped on its own; a bad open is no open", () => {
    const older: Record<string, unknown> = { ...attentionBody([]) };
    delete older["desk"];
    expect(agentsAttentionSchema.parse(older).desk).toEqual({
      paired: false,
      recent: [],
      open: null,
      reply: null,
    });
    const parsed = agentsAttentionSchema.parse({
      ...older,
      desk: {
        paired: true,
        recent: [entry(), { ...entry(), reason: "approved" }, { ...entry(), command: "approve" }],
        open: { id: "d1", run_id: RUN },
      },
    });
    expect(parsed.desk.recent).toEqual([entry()]);
    expect(parsed.desk.open).toBeNull();
    expect(agentsAttentionSchema.parse({ ...older, desk: "yes" }).desk.paired).toBe(false);
  });
});

describe("CM: words", () => {
  it.each([
    [{ command: "snooze", minutes: 60 }, "Snooze 60 min"],
    [{ command: "focus", minutes: 0 }, "Focus off"],
    [{ command: "focus", minutes: 30 }, "Focus 30 min"],
    [{ command: "focus", minutes: null }, "Focus until turned off"],
    [{ command: "open", minutes: null }, "Open"],
    [{ command: null, minutes: null }, "Unreadable command"],
  ] as const)("%o is %s", (given, text) => {
    expect(commandText(given)).toBe(text);
  });

  it("a result is done, or nothing/refused with its reason", () => {
    expect(resultText({ result: "done", reason: "done" })).toBe("done");
    expect(resultText({ result: "refused", reason: "changed" })).toBe(
      "refused: the row changed since the desk looked",
    );
    expect(resultText({ result: "nothing", reason: "app_closed" })).toBe("nothing: the app was not open");
    expect(resultText({ result: "refused", reason: "rate_limited", count: 300 })).toBe(
      "refused: too many commands, slowed down (300 times)",
    );
  });
});

describe("CM: the desk's open request", () => {
  const NOW = Date.parse("2026-12-01T09:05:00.000Z");
  const open = { id: "d1", run_id: RUN, until: "2026-12-01T09:05:20.000Z" };

  it("is acted on once, while in time, for a run id of the right shape", () => {
    expect(openToAct(open, new Set(), NOW)).toEqual(open);
    expect(openToAct(open, new Set(["d1"]), NOW)).toBeNull();
    expect(openToAct(open, new Set(), Date.parse(open.until))).toBeNull();
    expect(openToAct({ ...open, run_id: "../x" }, new Set(), NOW)).toBeNull();
    expect(openToAct({ ...open, until: "soon" }, new Set(), NOW)).toBeNull();
    expect(openToAct(null, new Set(), NOW)).toBeNull();
  });

  it("opens the Agents page once with the run highlighted and asked for", async () => {
    answer = attentionBody([], { desk: { paired: true, recent: [], open, reply: null } });
    const openAgents = vi.fn();
    const clock = () => NOW;
    function Probe() {
      useDeskOpenRequests(openAgents, clock);
      return null;
    }
    const { queryClient } = renderWithData(<Probe />);
    await waitFor(() => {
      expect(openAgents).toHaveBeenCalledTimes(1);
    });
    expect(useAlertHighlight.getState().runIds).toEqual([RUN]);
    expect(useDeskOpen.getState().request).toEqual({ runId: RUN, n: 1, until: Date.parse(open.until) });
    answer = { ...answer, desk: { ...answer.desk, recent: [entry()] } }; // a new answer, the same request
    await queryClient.invalidateQueries();
    await waitFor(() => {
      expect(queryClient.isFetching()).toBe(0);
    });
    expect(openAgents).toHaveBeenCalledTimes(1); // the same request is never acted on twice
  });

  it("a request the page could not take in time is never taken later", () => {
    const fresh = { runId: RUN, n: 1, until: NOW + 1000 };
    expect(deskRunNow(fresh, NOW)).toBe(RUN);
    expect(deskRunNow(fresh, NOW + 1000)).toBeNull();
    expect(deskRunNow({ ...fresh, runId: "../x" }, NOW)).toBeNull();
    useDeskOpen.setState({ request: { runId: RUN, n: 1, until: Date.now() - 1 } });
    expect(pendingDeskRun()).toBeNull(); // (a layout edit's "discard?" was cancelled minutes ago)
    useDeskOpen.setState({ request: { runId: RUN, n: 2, until: Date.now() + 30_000 } });
    expect(pendingDeskRun()).toBe(RUN);
  });
});
