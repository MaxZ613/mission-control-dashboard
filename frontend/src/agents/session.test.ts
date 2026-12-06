import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const invoke = vi.hoisted(() => vi.fn<(command: string, args: unknown) => Promise<unknown>>());
vi.mock("@tauri-apps/api/core", async (original) => ({
  ...(await original<typeof import("@tauri-apps/api/core")>()),
  invoke,
}));

import {
  canOpenSession,
  getSessionOpener,
  isUnsupported,
  openSession,
  recordingOpener,
  sessionName,
  setSessionOpener,
  tauriOpener,
  UNSUPPORTED_MS,
  useSessionSupport,
  type SessionLog,
} from "./session";

const GOOD = "local_0a1b2c3d-0000-4000-8000-00000000abcd";
const BAD = [
  "",
  "local_x",
  "local_0a1b2c3d-0000-4000-8000-00000000abc",
  "local_0A1B2C3D-0000-4000-8000-00000000ABCD",
  `${GOOD}\n`,
  ` ${GOOD}`,
  "local_../../../../../../../../../../windows",
  `https://example.com/${GOOD}`,
  `claude://claude.ai/epitaxy/${GOOD}`,
  "..",
  `local_${"a".repeat(5000)}`,
];

beforeEach(() => {
  invoke.mockReset();
  useSessionSupport.setState({ unsupportedAt: 0 });
});
afterEach(() => {
  setSessionOpener(undefined);
});

describe("the id check (the store's DESKTOP_ID_RX, the same rule as the Rust side)", () => {
  it("accepts a desktop id and refuses every other shape, null and undefined", () => {
    expect(canOpenSession(GOOD)).toBe(true);
    for (const id of [...BAD, null, undefined]) expect(canOpenSession(id)).toBe(false);
  });

  it("a malformed or planted id is answered 'invalid' without reaching any opener", async () => {
    const log: SessionLog = { opened: [], answer: "opened" };
    setSessionOpener(recordingOpener(log));
    for (const id of BAD) expect(await openSession(id)).toBe("invalid");
    expect(log.opened).toEqual([]);
    expect(invoke).not.toHaveBeenCalled();
  });
});

describe("the opener", () => {
  it("in tests (no Tauri) the default opener is the recorder: the real command is never reachable", async () => {
    const opener = getSessionOpener();
    expect(opener).not.toBe(tauriOpener);
    expect(await openSession(GOOD)).toBe("opened");
    expect(globalThis.__mcSessions?.opened).toContain(GOOD);
    expect(invoke).not.toHaveBeenCalled();
  });

  it("the Tauri opener passes the id only, and maps the command's answers (anything odd or a failure is unsupported)", async () => {
    invoke.mockResolvedValueOnce("opened");
    expect(await tauriOpener.open(GOOD)).toBe("opened");
    expect(invoke).toHaveBeenCalledWith("open_desktop_session", { desktopId: GOOD });
    invoke.mockResolvedValueOnce("invalid");
    expect(await tauriOpener.open(GOOD)).toBe("invalid");
    invoke.mockResolvedValueOnce("unsupported");
    expect(await tauriOpener.open(GOOD)).toBe("unsupported");
    invoke.mockResolvedValueOnce("claude://somewhere");
    expect(await tauriOpener.open(GOOD)).toBe("unsupported");
    invoke.mockRejectedValueOnce(new Error("no such command"));
    expect(await tauriOpener.open(GOOD)).toBe("unsupported");
  });

  it("an unsupported answer is remembered for every button for a while; an opened one clears it", async () => {
    const log: SessionLog = { opened: [], answer: "unsupported" };
    setSessionOpener(recordingOpener(log));
    expect(await openSession(GOOD, () => 1_000)).toBe("unsupported");
    const at = useSessionSupport.getState().unsupportedAt;
    expect(at).toBe(1_000);
    expect(isUnsupported(at, 1_000 + UNSUPPORTED_MS - 1)).toBe(true);
    expect(isUnsupported(at, 1_000 + UNSUPPORTED_MS)).toBe(false);
    expect(isUnsupported(0, 5)).toBe(false);
    log.answer = "opened";
    await openSession(GOOD, () => 2_000);
    expect(useSessionSupport.getState().unsupportedAt).toBe(0);
    log.answer = "invalid"; // the Rust side refused it: says nothing about the handler
    useSessionSupport.setState({ unsupportedAt: 7 });
    await openSession(GOOD, () => 3_000);
    expect(useSessionSupport.getState().unsupportedAt).toBe(7);
  });
});

describe("the session name (what Copy session name copies)", () => {
  it("is the title when there is one", () => {
    expect(
      sessionName({ title: "Refactor the parser", project: "Orion", kind: "claude-code" }, "Claude"),
    ).toBe("Refactor the parser");
  });

  it("else the project (or the agent's name) and the start time when known", () => {
    const started = "2026-11-16T10:00:00.000Z";
    const when = new Date(started).toLocaleString("en-US", { dateStyle: "medium", timeStyle: "short" });
    expect(
      sessionName({ title: null, project: "Orion", kind: "claude-code", started }, "Claude", "en-US"),
    ).toBe(`Orion, started ${when}`);
    expect(sessionName({ title: "", project: null, kind: "claude-code", started }, "Claude", "en-US")).toBe(
      `Claude, started ${when}`,
    );
    expect(sessionName({ title: null, project: "Orion", kind: "claude-code" }, "Claude")).toBe("Orion");
    expect(sessionName({ title: null, project: null, kind: "x", started: "not a time" }, "Claude")).toBe(
      "Claude",
    );
    expect(sessionName({ title: null, project: null, kind: "x", started: null }, "Claude")).toBe("Claude");
  });
});
