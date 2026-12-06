import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type AgentsAttention, type DeskReply, deskReplySchema } from "@/api/agents";
import { recordingOpener, setSessionOpener, type SessionLog } from "@/agents/session";
import { DEFAULT_SETTINGS, useSettings } from "@/settings";
import { AGENTS_BASE, attentionBody, signedJson, yourTurnItem } from "@/test/agents";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { commandText, resultText } from "./desk";
import { DeskReplyCard } from "./DeskReplyCard";
import {
  afterTap,
  CARD_TITLE,
  CHANGED_TEXT,
  CLEAR_AFTER_MS,
  CLEAR_YOURSELF,
  GATE_NOTE,
  GONE_TEXT,
  markerToShow,
  NOT_COPIED,
  OPENED_DESKTOP,
  OPENED_NO_DESKTOP,
  scheduleClear,
  timeLeft,
  USE_NOTE,
  type ReplyClipboard,
} from "./deskReply";

/* 5.2 RP: the desk reply's confirm card. The app learns of a reply from the attention answer's marker (never its words),
 * asks for the text through the signed settings route, and on "Copy and open" re-checks it in the collector, copies it
 * and opens the session. Nothing is sent from here: the user pastes it and presses Enter in the Claude app. */

const RUN = "0a1b2c3d-0000-4000-8000-0000000000d1";
const DESKTOP = "local_0a1b2c3d-0000-4000-8000-0000000000d1";
const TEXT = "CANARY yes, go ahead with option 2";
const ID = "d0123456789abcdef";

let sent: unknown[] = [];
let answer: AgentsAttention;
let tapResult: "opened" | "changed" | "gone" = "opened";
let tapReply: DeskReply | null = null;
let log: SessionLog;

function until(ms = 100_000): string {
  return new Date(Date.now() + ms).toISOString();
}

function reply(overrides: Partial<DeskReply> = {}): DeskReply {
  return {
    id: ID,
    text: TEXT,
    label: "Vega",
    run_id: RUN,
    until: until(),
    length: TEXT.length,
    ...overrides,
  };
}

function fakeClipboard(): ReplyClipboard & { value: string } {
  const clip = {
    value: "earlier",
    writeText: vi.fn((text: string) => {
      clip.value = text;
      return Promise.resolve();
    }),
    readText: vi.fn(() => Promise.resolve(clip.value)),
  };
  return clip;
}

beforeEach(() => {
  sent = [];
  tapResult = "opened";
  tapReply = null;
  log = { opened: [], answer: "opened" };
  setSessionOpener(recordingOpener(log));
  useSettings.setState({ ...DEFAULT_SETTINGS, privacy: "off" });
  answer = {
    ...attentionBody([], {
      desk: { paired: true, recent: [], open: null, reply: { id: ID, until: until() } },
    }),
    your_turn: [yourTurnItem({ run_id: RUN, desktop_id: DESKTOP })],
  };
  server.use(
    http.get(`${AGENTS_BASE}/api/agents/attention`, ({ request }) => signedJson(request, answer)),
    http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
      const change = (await request.clone().json()) as { desk_reply: string; id: string };
      sent.push(change);
      if (change.desk_reply === "view")
        return signedJson(request, { ok: true, result: "waiting", reply: reply() });
      if (change.desk_reply === "cancel")
        return signedJson(request, { ok: true, result: "cancelled", reply: null });
      return signedJson(request, {
        ok: true,
        result: tapResult,
        reply: tapResult === "opened" ? (tapReply ?? reply()) : null,
      });
    }),
  );
});
afterEach(() => {
  setSessionOpener(undefined);
  vi.useRealTimers();
});

describe("RP: the confirm card", () => {
  it("shows the full text and its target, and nothing is sent until the user acts", async () => {
    renderWithData(<DeskReplyCard clipboard={fakeClipboard} />);
    expect(await screen.findByRole("dialog", { name: CARD_TITLE })).toBeInTheDocument();
    expect(screen.getByLabelText("The reply")).toHaveTextContent(TEXT);
    expect(screen.getByText("Vega")).toBeInTheDocument();
    expect(screen.getByText(GATE_NOTE)).toBeInTheDocument();
    expect(sent).toEqual([{ desk_reply: "view", id: ID }]); // a view only: no tap, no cancel
    expect(log.opened).toEqual([]);
  });

  it("Copy and open re-checks in the collector, copies the text and opens the session", async () => {
    const clip = fakeClipboard();
    renderWithData(<DeskReplyCard clipboard={() => clip} />);
    await userEvent.click(await screen.findByRole("button", { name: "Copy and open" }));
    expect(await screen.findByText(OPENED_DESKTOP)).toBeInTheDocument();
    expect(sent).toEqual([
      { desk_reply: "view", id: ID },
      { desk_reply: "open", id: ID },
    ]);
    expect(clip.value).toBe(TEXT);
    expect(log.opened).toEqual([DESKTOP]);
    expect(screen.queryByRole("button", { name: "Copy and open" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("says to paste by hand when the session has no desktop link (a terminal session)", async () => {
    answer = { ...answer, your_turn: [yourTurnItem({ run_id: RUN, desktop_id: null })] };
    renderWithData(<DeskReplyCard clipboard={fakeClipboard} />);
    await userEvent.click(await screen.findByRole("button", { name: "Copy and open" }));
    expect(await screen.findByText(OPENED_NO_DESKTOP)).toBeInTheDocument();
    expect(log.opened).toEqual([]);
  });

  it("copies nothing and opens nothing when the session changed since the desk heard the user", async () => {
    tapResult = "changed";
    const clip = fakeClipboard();
    renderWithData(<DeskReplyCard clipboard={() => clip} />);
    await userEvent.click(await screen.findByRole("button", { name: "Copy and open" }));
    expect(await screen.findByText(CHANGED_TEXT)).toBeInTheDocument();
    expect(clip.value).toBe("earlier");
    expect(log.opened).toEqual([]);
  });

  it("Cancel drops the reply in the collector and closes the card", async () => {
    renderWithData(<DeskReplyCard clipboard={fakeClipboard} />);
    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(sent).toEqual([
      { desk_reply: "view", id: ID },
      { desk_reply: "cancel", id: ID },
    ]);
  });

  it("asks for the text again on the next answer when a view was lost (a busy collector)", async () => {
    let failures = 1;
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
        const change = (await request.clone().json()) as { desk_reply: string; id: string };
        sent.push(change);
        if (failures > 0) {
          failures -= 1;
          return signedJson(request, { error: "busy" }, 503);
        }
        return signedJson(request, { ok: true, result: "waiting", reply: reply() });
      }),
    );
    const { queryClient } = renderWithData(<DeskReplyCard clipboard={fakeClipboard} />);
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await queryClient.refetchQueries(); // the next attention poll, the marker still there
    expect(await screen.findByRole("dialog", { name: CARD_TITLE })).toBeInTheDocument();
    expect(sent).toEqual([
      { desk_reply: "view", id: ID },
      { desk_reply: "view", id: ID },
    ]);
  });

  it("turns to 'no longer waiting' when the marker goes (undone or cancelled elsewhere)", async () => {
    const { queryClient } = renderWithData(<DeskReplyCard clipboard={fakeClipboard} />);
    expect(await screen.findByRole("button", { name: "Copy and open" })).toBeInTheDocument();
    answer = { ...answer, desk: { ...answer.desk, reply: null } };
    await queryClient.refetchQueries();
    expect(await screen.findByText(GONE_TEXT)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy and open" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Close" })).toBeInTheDocument();
  });

  it("takes printable ASCII only, 1 to 120 characters, in the text and the label", () => {
    expect(deskReplySchema.safeParse(reply({ text: "a".repeat(120), length: 120 })).success).toBe(true);
    for (const text of [
      "a".repeat(121),
      "",
      "yes" + String.fromCodePoint(0xfe0f),
      "x" + String.fromCodePoint(0x3164),
    ])
      expect(deskReplySchema.safeParse(reply({ text })).success).toBe(false);
    expect(deskReplySchema.safeParse(reply({ label: "Vega" + String.fromCodePoint(0x202e) })).success).toBe(
      false,
    );
  });

  it("says to use it only for what the user just said to the desk", async () => {
    renderWithData(<DeskReplyCard clipboard={fakeClipboard} />);
    expect(await screen.findByText(USE_NOTE)).toBeInTheDocument();
    expect(screen.getByText(GATE_NOTE)).toBeInTheDocument();
    expect(screen.getByLabelText("The reply")).toHaveAttribute("dir", "auto");
  });

  it.each([
    ["other words", { text: "something else entirely" }],
    ["another session", { run_id: "0a1b2c3d-0000-4000-8000-0000000000d9" }],
  ])("copies nothing when the tap hands back %s than the card showed", async (_name, change) => {
    tapReply = reply(change);
    const clip = fakeClipboard();
    renderWithData(<DeskReplyCard clipboard={() => clip} />);
    await userEvent.click(await screen.findByRole("button", { name: "Copy and open" }));
    expect(await screen.findByText(CHANGED_TEXT)).toBeInTheDocument();
    expect(clip.value).toBe("earlier");
    expect(log.opened).toEqual([]);
  });

  it("says to clear the clipboard by hand when the app can't read it back", async () => {
    const clip = {
      value: "earlier",
      writeText: vi.fn((text: string) => {
        clip.value = text;
        return Promise.resolve();
      }),
      readText: vi.fn(() => Promise.reject(new Error("denied"))),
    };
    renderWithData(<DeskReplyCard clipboard={() => clip} />);
    await userEvent.click(await screen.findByRole("button", { name: "Copy and open" }));
    expect(await screen.findByText(`${OPENED_DESKTOP} ${CLEAR_YOURSELF}`)).toBeInTheDocument();
    expect(clip.value).toBe(TEXT);
  });

  it("shows nothing without a marker, or for a marker already past its time", async () => {
    answer = { ...answer, desk: { ...answer.desk, reply: null } };
    const { unmount } = renderWithData(<DeskReplyCard clipboard={fakeClipboard} />);
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    unmount();
    expect(markerToShow({ id: ID, until: until(-1) }, new Set(), Date.now())).toBeNull();
    expect(markerToShow({ id: ID, until: until() }, new Set([ID]), Date.now())).toBeNull();
    expect(markerToShow({ id: ID, until: "nonsense" }, new Set(), Date.now())).toBeNull();
    expect(sent).toEqual([]);
  });
});

describe("RP: the clipboard", () => {
  it("is cleared after a minute only while it still holds the reply", async () => {
    vi.useFakeTimers();
    const clip = fakeClipboard();
    clip.value = TEXT;
    scheduleClear(TEXT, clip);
    await vi.advanceTimersByTimeAsync(CLEAR_AFTER_MS - 1);
    expect(clip.value).toBe(TEXT);
    await vi.advanceTimersByTimeAsync(1);
    expect(clip.value).toBe("");
  });

  it("is never cleared when the user copied something else since, or when it can't be read", async () => {
    vi.useFakeTimers();
    const clip = fakeClipboard();
    clip.value = TEXT;
    scheduleClear(TEXT, clip);
    clip.value = "the user's own copy";
    await vi.advanceTimersByTimeAsync(CLEAR_AFTER_MS);
    expect(clip.value).toBe("the user's own copy");
    const blind = {
      value: TEXT,
      writeText: vi.fn(() => Promise.resolve()),
      readText: vi.fn(() => Promise.reject(new Error("no"))),
    };
    scheduleClear(TEXT, blind);
    await vi.advanceTimersByTimeAsync(CLEAR_AFTER_MS);
    expect(blind.writeText).not.toHaveBeenCalled();
  });

  it("a cancelled timer clears nothing", async () => {
    vi.useFakeTimers();
    const clip = fakeClipboard();
    clip.value = TEXT;
    scheduleClear(TEXT, clip)();
    await vi.advanceTimersByTimeAsync(CLEAR_AFTER_MS * 2);
    expect(clip.value).toBe(TEXT);
  });
});

describe("RP: words", () => {
  it("names each outcome of the tap", () => {
    const opened = { ok: true as const, result: "opened" as const, reply: reply() };
    expect(afterTap(opened, true, true).text).toBe(OPENED_DESKTOP);
    expect(afterTap(opened, true, false).text).toBe(OPENED_NO_DESKTOP);
    expect(afterTap(opened, false, true).text).toBe(NOT_COPIED);
    expect(afterTap({ ok: true, result: "changed", reply: null }, false, false).text).toBe(CHANGED_TEXT);
    expect(afterTap({ ok: true, result: "gone", reply: null }, false, false).text).toBe(GONE_TEXT);
  });

  it("counts down the time left", () => {
    const now = Date.parse("2026-12-01T10:00:00.000Z");
    expect(timeLeft("2026-12-01T10:01:45.000Z", now)).toBe("1:45");
    expect(timeLeft("2026-12-01T09:59:00.000Z", now)).toBe("0:00");
  });

  it("logs a reply by its length, never its words", () => {
    expect(commandText({ command: "reply", minutes: null, length: 42 })).toBe("Reply (42 characters)");
    expect(commandText({ command: "reply", minutes: null, length: 1 })).toBe("Reply (1 character)");
    expect(commandText({ command: "reply", minutes: null, length: null })).toBe("Reply");
    expect(resultText({ result: "done", reason: "waiting" })).toBe("waiting for you to confirm");
    expect(resultText({ result: "done", reason: "sent" })).toBe("sent");
    expect(resultText({ result: "refused", reason: "ambiguous" })).toBe(
      "refused: more than one session was waiting",
    );
    expect(resultText({ result: "nothing", reason: "expired" })).toBe("nothing: not confirmed in time");
  });
});
