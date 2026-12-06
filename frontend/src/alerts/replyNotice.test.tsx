import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { type AgentsAttention, type DeskReply } from "@/api/agents";
import { recordingOpener, setSessionOpener, type SessionLog } from "@/agents/session";
import { DEFAULT_SETTINGS, useSettings } from "@/settings";
import { AGENTS_BASE, attentionBody, signedJson, yourTurnItem } from "@/test/agents";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import { DeskReplyCard } from "./DeskReplyCard";
import { CARD_TITLE, CHANGED_TEXT, OPENED_DESKTOP, type ReplyClipboard } from "./deskReply";
import { recordingNotifier, type Notifier, type ToastLog } from "./notifier";
import { usePermission } from "./permission";
import {
  mayTakeFocus,
  planReplyNotice,
  REPLY_TOAST_BODY,
  REPLY_TOAST_ID,
  REPLY_TOAST_TITLE,
  resetReplyNotices,
  type ReplyNoticeFacts,
} from "./replyNotice";
import { useAlertToasts } from "./useAlertToasts";

/* 5.2 RW (RP2): the reply notification and the focus rule, against MSW's signed answers, a recording notifier (never an
 * OS toast) and the browser's focus faked at document.hasFocus. The trust line is RP's: these tests check that nothing
 * here copies, sends or names anything, and that Enter is the very same tap (with its re-check). */

const RUN = "0a1b2c3d-0000-4000-8000-0000000000d1";
const DESKTOP = "local_0a1b2c3d-0000-4000-8000-0000000000d1";
const TEXT = "CANARY yes, go ahead with option 2";
const LABEL = "CANARYSESSION Vega";
const ID = "d0123456789abcdef";

let sent: { desk_reply: string; id: string }[] = [];
let answer: AgentsAttention;
let tapReply: DeskReply | null = null;
let viewResult: "waiting" | "gone" = "waiting";
let log: ToastLog;
let notifier: Notifier;
let sessions: SessionLog;
let focused = false;

function until(ms = 100_000): string {
  return new Date(Date.now() + ms).toISOString();
}

function reply(overrides: Partial<DeskReply> = {}): DeskReply {
  return { id: ID, text: TEXT, label: LABEL, run_id: RUN, until: until(), length: TEXT.length, ...overrides };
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

/** The window gains (or loses) the focus the way a browser says it: document.hasFocus, then the window's event. */
function setWindow(hasFocus: boolean) {
  focused = hasFocus;
  act(() => {
    window.dispatchEvent(new FocusEvent(hasFocus ? "focus" : "blur"));
  });
}

beforeEach(() => {
  resetReplyNotices();
  sent = [];
  tapReply = null;
  viewResult = "waiting";
  focused = false;
  sessions = { opened: [], answer: "opened" };
  setSessionOpener(recordingOpener(sessions));
  useSettings.setState({ ...DEFAULT_SETTINGS, privacy: "off" });
  usePermission.setState({ state: "granted" });
  log = { shown: [], click: () => undefined, permission: "granted" };
  notifier = recordingNotifier(log);
  vi.spyOn(document, "hasFocus").mockImplementation(() => focused);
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
        return signedJson(
          request,
          viewResult === "waiting"
            ? { ok: true, result: "waiting", reply: reply() }
            : { ok: true, result: "gone", reply: null },
        );
      if (change.desk_reply === "cancel")
        return signedJson(request, { ok: true, result: "cancelled", reply: null });
      return signedJson(request, { ok: true, result: "opened", reply: tapReply ?? reply() });
    }),
  );
});
afterEach(() => {
  setSessionOpener(undefined);
  vi.restoreAllMocks();
  vi.useRealTimers();
});

const confirmButton = () => screen.getByRole("button", { name: "Copy and open" });

async function showCard(clip = fakeClipboard()) {
  const view = renderWithData(<DeskReplyCard clipboard={() => clip} notifier={notifier} />);
  expect(await screen.findByRole("dialog", { name: CARD_TITLE })).toBeInTheDocument();
  return { ...view, clip };
}

describe("RW: planReplyNotice (one rule per case)", () => {
  const base: ReplyNoticeFacts = {
    live: true,
    until: new Date(2_000_000).toISOString(),
    now: 1_000_000,
    focused: false,
    enabled: true,
    granted: true,
    held: false,
  };
  it("shows for a live reply while the window is elsewhere", () => {
    expect(planReplyNotice(base)).toBe("show");
  });
  it("skips a reply that lapsed or was cancelled before the card showed", () => {
    expect(planReplyNotice({ ...base, live: false })).toBe("skip");
    expect(planReplyNotice({ ...base, now: 2_000_000 })).toBe("skip");
    expect(planReplyNotice({ ...base, until: "not a time" })).toBe("skip");
  });
  it("skips while the window is in front (the card is on screen)", () => {
    expect(planReplyNotice({ ...base, focused: true })).toBe("skip");
  });
  it("respects Settings → Notifications, the permission and focus mode's hold everything", () => {
    expect(planReplyNotice({ ...base, enabled: false })).toBe("skip");
    expect(planReplyNotice({ ...base, granted: false })).toBe("skip");
    expect(planReplyNotice({ ...base, held: true })).toBe("skip");
  });
  it("waits while the permission is not known yet", () => {
    expect(planReplyNotice({ ...base, granted: null })).toBe("wait");
  });
});

describe("RW: the reply notification", () => {
  it("a reply arriving while the window is elsewhere sends one notification and moves no focus", async () => {
    const before = document.createElement("input");
    document.body.append(before);
    before.focus();
    const { queryClient } = await showCard();
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
    expect(document.activeElement).toBe(before); // the card took nothing
    await act(async () => {
      await queryClient.refetchQueries(); // later polls, the same reply: still one
    });
    expect(log.shown).toHaveLength(1);
    expect(sent).toEqual([{ desk_reply: "view", id: ID }]); // nothing tapped, nothing copied
    before.remove();
  });

  it("carries fixed words only: never the reply's text nor the session's name", async () => {
    await showCard();
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
    expect(log.shown[0]).toEqual({ id: REPLY_TOAST_ID, title: REPLY_TOAST_TITLE, body: REPLY_TOAST_BODY });
    const payload = JSON.stringify(log.shown);
    expect(payload).not.toContain("CANARY");
    expect(payload).not.toContain("Vega");
    expect(payload).not.toContain(RUN);
  });

  it("one per reply: a card shown again for the same reply sends none", async () => {
    const first = await showCard();
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
    first.unmount();
    await showCard();
    await new Promise((r) => setTimeout(r, 50));
    expect(log.shown).toHaveLength(1);
  });

  it("sends none for a reply cancelled or lapsed before the card shows", async () => {
    viewResult = "gone"; // the view finds it gone: no card
    renderWithData(<DeskReplyCard clipboard={fakeClipboard} notifier={notifier} />);
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(log.shown).toEqual([]);
  });

  it("sends none when the marker went between the view and the card (cancelled elsewhere)", async () => {
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/settings`, async ({ request }) => {
        sent.push((await request.clone().json()) as { desk_reply: string; id: string });
        await held;
        return signedJson(request, { ok: true, result: "waiting", reply: reply() });
      }),
    );
    const { queryClient } = renderWithData(<DeskReplyCard clipboard={fakeClipboard} notifier={notifier} />);
    await waitFor(() => {
      expect(sent).toHaveLength(1); // the view is on its way
    });
    answer = { ...answer, desk: { ...answer.desk, reply: null } };
    await act(async () => {
      await queryClient.refetchQueries();
    });
    release();
    expect(await screen.findByText("That reply is no longer waiting.")).toBeInTheDocument();
    expect(log.shown).toEqual([]);
  });

  it("sends none while the window is in front, with notifications off, refused, or under hold everything", async () => {
    focused = true;
    const a = await showCard();
    await new Promise((r) => setTimeout(r, 50));
    a.unmount();
    resetReplyNotices();
    focused = false;
    useSettings.setState({ notifications: { ...DEFAULT_SETTINGS.notifications, enabled: false } });
    const b = await showCard();
    await new Promise((r) => setTimeout(r, 50));
    b.unmount();
    resetReplyNotices();
    useSettings.setState({ notifications: DEFAULT_SETTINGS.notifications });
    usePermission.setState({ state: "denied" });
    const c = await showCard();
    await new Promise((r) => setTimeout(r, 50));
    c.unmount();
    resetReplyNotices();
    usePermission.setState({ state: "granted" });
    answer = {
      ...answer,
      hold: { since: new Date(Date.now() - 60_000).toISOString(), until: null },
      hold_all: true,
    };
    await showCard();
    await new Promise((r) => setTimeout(r, 50));
    expect(log.shown).toEqual([]);
  });

  it("plain focus mode (your turn held, needs you not) still sends it", async () => {
    answer = {
      ...answer,
      hold: { since: new Date(Date.now() - 60_000).toISOString(), until: null },
      hold_all: false,
    };
    await showCard();
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
  });

  it("waits for the permission to be known, then sends it once", async () => {
    usePermission.setState({ state: null });
    await showCard();
    await new Promise((r) => setTimeout(r, 50));
    expect(log.shown).toEqual([]);
    act(() => {
      usePermission.setState({ state: "granted" });
    });
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
  });

  it("a click on it changes no page (the toast listener leaves the reply's id alone)", async () => {
    const openAgents = vi.fn();
    function Toasts() {
      useAlertToasts({ agentsVisible: false, openAgents, notifier });
      return null;
    }
    renderWithData(<Toasts />);
    await waitFor(() => {
      expect(typeof log.click).toBe("function");
    });
    await new Promise((r) => setTimeout(r, 20));
    act(() => {
      log.click(REPLY_TOAST_ID);
    });
    expect(openAgents).not.toHaveBeenCalled();
    act(() => {
      log.click(12345); // any other toast still opens the Agents page
    });
    expect(openAgents).toHaveBeenCalledTimes(1);
  });
});

describe("RW: the focus rule", () => {
  it("the window gaining focus focuses Copy and open; a reply arriving does not", async () => {
    await showCard();
    expect(document.activeElement).not.toBe(confirmButton());
    setWindow(true);
    await waitFor(() => {
      expect(document.activeElement).toBe(confirmButton());
    });
  });

  it("a control inside the page getting focus is not the window gaining it", async () => {
    await showCard();
    focused = true;
    const other = document.createElement("button");
    document.body.append(other);
    act(() => {
      other.focus(); // a focus event on an element (it does not bubble, but a capture listener would see it)
      other.dispatchEvent(new FocusEvent("focus", { bubbles: true }));
    });
    await new Promise((r) => setTimeout(r, 20));
    expect(document.activeElement).toBe(other);
    other.remove();
  });

  it("never takes the focus from a field the user types into", async () => {
    await showCard();
    const field = document.createElement("textarea");
    document.body.append(field);
    field.focus();
    setWindow(true);
    await new Promise((r) => setTimeout(r, 20));
    expect(document.activeElement).toBe(field);
    field.remove();
  });

  it("never takes the focus from another control in the page (a dialog's button, a Snooze choice)", async () => {
    await showCard();
    const other = document.createElement("button");
    other.textContent = "Snooze 1 h";
    document.body.append(other);
    other.focus();
    setWindow(true); // (the window back after another toast's click, or a Windows Hello prompt)
    await new Promise((r) => setTimeout(r, 20));
    expect(document.activeElement).toBe(other);
    other.remove();
  });

  it("moves the focus to Copy and open from elsewhere inside the card (Cancel)", async () => {
    await showCard();
    screen.getByRole("button", { name: "Cancel" }).focus();
    setWindow(true);
    await waitFor(() => {
      expect(document.activeElement).toBe(confirmButton());
    });
  });

  it("does nothing when the window lost the focus again at once", async () => {
    await showCard();
    act(() => {
      focused = false;
      window.dispatchEvent(new FocusEvent("focus")); // (document.hasFocus says no by the time the rule runs)
    });
    await new Promise((r) => setTimeout(r, 20));
    expect(document.activeElement).not.toBe(confirmButton());
  });

  it("once the card is done (a tap answered), the window gaining focus focuses nothing", async () => {
    await showCard();
    await userEvent.click(confirmButton());
    expect(await screen.findByText(OPENED_DESKTOP)).toBeInTheDocument();
    const close = screen.getByRole("button", { name: "Close" });
    (document.activeElement as HTMLElement | null)?.blur();
    setWindow(true);
    await new Promise((r) => setTimeout(r, 20));
    expect(document.activeElement).not.toBe(close);
  });

  it("Enter on the focused button is the same tap: re-checked, copied, opened", async () => {
    const { clip } = await showCard();
    setWindow(true);
    await waitFor(() => {
      expect(document.activeElement).toBe(confirmButton());
    });
    await userEvent.keyboard("{Enter}");
    expect(await screen.findByText(OPENED_DESKTOP)).toBeInTheDocument();
    expect(sent).toEqual([
      { desk_reply: "view", id: ID },
      { desk_reply: "open", id: ID },
    ]);
    expect(clip.value).toBe(TEXT);
    expect(sessions.opened).toEqual([DESKTOP]);
  });

  it("Enter refuses a changed reply the way the tap does: nothing copied, nothing opened", async () => {
    tapReply = reply({ text: "a different text" });
    const { clip } = await showCard();
    setWindow(true);
    await waitFor(() => {
      expect(document.activeElement).toBe(confirmButton());
    });
    await userEvent.keyboard("{Enter}");
    expect(await screen.findByText(CHANGED_TEXT)).toBeInTheDocument();
    expect(clip.value).toBe("earlier");
    expect(sessions.opened).toEqual([]);
  });

  it("nothing is copied or opened by the notification or the focus alone", async () => {
    const { clip } = await showCard();
    await waitFor(() => {
      expect(log.shown).toHaveLength(1);
    });
    setWindow(true);
    await waitFor(() => {
      expect(document.activeElement).toBe(confirmButton());
    });
    await new Promise((r) => setTimeout(r, 50));
    expect(clip.value).toBe("earlier"); // nothing was written to the clipboard
    expect(sessions.opened).toEqual([]);
    expect(sent).toEqual([{ desk_reply: "view", id: ID }]);
  });
});

describe("RW: mayTakeFocus", () => {
  it("only from nothing (the page itself) or from inside the card; never from another control or field", () => {
    const card = document.createElement("section");
    const inside = document.createElement("button");
    card.append(inside);
    expect(mayTakeFocus(null, card)).toBe(true);
    expect(mayTakeFocus(document.body, card)).toBe(true);
    expect(mayTakeFocus(document.documentElement, card)).toBe(true);
    expect(mayTakeFocus(inside, card)).toBe(true);
    expect(mayTakeFocus(document.createElement("button"), card)).toBe(false);
    expect(mayTakeFocus(document.createElement("textarea"), card)).toBe(false);
    expect(mayTakeFocus(inside, null)).toBe(false);
  });
});
