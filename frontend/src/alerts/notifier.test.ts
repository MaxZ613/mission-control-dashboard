import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/* The plugin is mocked at its JS boundary: these tests prove the wrapper's contract and never reach an OS toast. */
const plugin = vi.hoisted(() => ({
  isPermissionGranted: vi.fn<() => Promise<boolean>>(),
  requestPermission: vi.fn<() => Promise<string>>(),
  sendNotification: vi.fn<(options: unknown) => void>(),
  onAction: vi.fn<(cb: (payload: unknown) => void) => Promise<{ unregister: () => Promise<void> }>>(),
}));
vi.mock("@tauri-apps/plugin-notification", () => plugin);
const invoke = vi.hoisted(() => vi.fn<(command: string) => Promise<unknown>>());
vi.mock("@tauri-apps/api/core", async (original) => ({
  ...(await original<typeof import("@tauri-apps/api/core")>()),
  invoke,
}));

import { getNotifier, recordingNotifier, setNotifier, tauriNotifier, type ToastLog } from "./notifier";

function setTauri(on: boolean) {
  Object.defineProperty(globalThis, "isTauri", { value: on, configurable: true, writable: true });
}

beforeEach(() => {
  for (const fn of Object.values(plugin)) fn.mockReset();
});
afterEach(() => {
  setTauri(false);
  setNotifier(undefined);
  vi.unstubAllGlobals();
});

describe("tauriNotifier (the plugin wrapper)", () => {
  it("permission: granted, else the plugin's stored answer (denied), else default; a throw is denied", async () => {
    plugin.isPermissionGranted.mockResolvedValue(true);
    expect(await tauriNotifier.permission()).toBe("granted");
    plugin.isPermissionGranted.mockResolvedValue(false);
    vi.stubGlobal("Notification", { permission: "denied" });
    expect(await tauriNotifier.permission()).toBe("denied");
    vi.stubGlobal("Notification", { permission: "default" });
    expect(await tauriNotifier.permission()).toBe("default");
    vi.stubGlobal("Notification", undefined);
    expect(await tauriNotifier.permission()).toBe("default");
    plugin.isPermissionGranted.mockRejectedValue(new Error("no plugin"));
    expect(await tauriNotifier.permission()).toBe("denied");
  });

  it("request: the plugin's answer; prompt-like answers are default; a throw is denied", async () => {
    for (const [answer, expected] of [
      ["granted", "granted"],
      ["denied", "denied"],
      ["default", "default"],
      ["prompt", "default"],
    ] as const) {
      plugin.requestPermission.mockResolvedValue(answer);
      expect(await tauriNotifier.request()).toBe(expected);
    }
    plugin.requestPermission.mockRejectedValue(new Error("no"));
    expect(await tauriNotifier.request()).toBe("denied");
  });

  it("show sends only the id, the title and the body; a refusal is swallowed", () => {
    tauriNotifier.show({ id: 7, title: "Orion needs approval", body: "Mission Control · Agents" });
    expect(plugin.sendNotification).toHaveBeenCalledWith({
      id: 7,
      title: "Orion needs approval",
      body: "Mission Control · Agents",
    });
    plugin.sendNotification.mockImplementation(() => {
      throw new Error("refused");
    });
    expect(() => {
      tauriNotifier.show({ id: 8, title: "t", body: "b" });
    }).not.toThrow();
  });

  it("onClick reports the clicked toast's id (null when the payload has none) and unregisters", async () => {
    let handler: ((payload: unknown) => void) | undefined;
    const unregister = vi.fn(() => Promise.resolve());
    plugin.onAction.mockImplementation((cb) => {
      handler = cb;
      return Promise.resolve({ unregister });
    });
    const clicks: (number | null)[] = [];
    const stop = await tauriNotifier.onClick((id) => clicks.push(id));
    handler?.({ actionId: "tap", notification: { id: 1234, title: "x" } });
    handler?.({ actionId: "tap", notification: { id: "1234" } });
    handler?.({ actionId: "tap", notification: null });
    handler?.({ actionId: "tap" });
    handler?.({ actionId: "tap", notification: { id: 1.5 } });
    // not a click on the toast itself: a stage 4a button, or no action id at all (matching the Rust side)
    handler?.({ actionId: "approve", notification: { id: 1234 } });
    handler?.({ notification: { id: 1234 } });
    handler?.(null);
    expect(clicks).toEqual([1234, null, null, null, null]);
    stop();
    expect(unregister).toHaveBeenCalledTimes(1);
    plugin.onAction.mockRejectedValue(new Error("no plugin"));
    const noop = await tauriNotifier.onClick(() => undefined);
    expect(() => {
      noop();
    }).not.toThrow();
  });
});

describe("HC-app: the toasts' identity", () => {
  it("is the Rust command's answer; anything else, or a failed call, is app", async () => {
    invoke.mockReset();
    invoke.mockResolvedValueOnce("build-folder");
    expect(await tauriNotifier.identity()).toBe("build-folder");
    expect(invoke).toHaveBeenCalledWith("toast_identity");
    invoke.mockResolvedValueOnce("app");
    expect(await tauriNotifier.identity()).toBe("app");
    invoke.mockResolvedValueOnce("powershell");
    expect(await tauriNotifier.identity()).toBe("app");
    invoke.mockRejectedValueOnce(new Error("not allowed"));
    expect(await tauriNotifier.identity()).toBe("app");
  });

  it("the stand-in reports app unless the log says build-folder", async () => {
    const log: ToastLog = { shown: [], click: () => undefined, permission: "granted" };
    expect(await recordingNotifier(log).identity()).toBe("app");
    log.identity = "build-folder";
    expect(await recordingNotifier(log).identity()).toBe("build-folder");
  });
});

describe("the browser stand-in and the choice", () => {
  it("records toasts, never calls window.Notification, and reports clicks to listeners until they stop", async () => {
    const Notification = vi.fn();
    vi.stubGlobal("Notification", Notification);
    const log: ToastLog = { shown: [], click: () => undefined, permission: "granted" };
    const notifier = recordingNotifier(log);
    notifier.show({ id: 3, title: "An agent needs input", body: "b" });
    expect(log.shown).toEqual([{ id: 3, title: "An agent needs input", body: "b" }]);
    expect(Notification).not.toHaveBeenCalled();
    const clicks: (number | null)[] = [];
    const stop = await notifier.onClick((id) => clicks.push(id));
    log.click(3);
    log.click(3, "approve"); // a toast button is not a click on the toast
    stop();
    log.click(4);
    expect(clicks).toEqual([3]);
    expect(await notifier.permission()).toBe("granted");
    log.permission = "denied";
    expect(await notifier.request()).toBe("denied");
    log.permission = "default";
    expect(await notifier.request()).toBe("granted");
  });

  it("the app's notifier is the plugin in Tauri and the recorder elsewhere", () => {
    setTauri(true);
    expect(getNotifier()).toBe(tauriNotifier);
    setNotifier(undefined);
    setTauri(false);
    const browser = getNotifier();
    expect(browser).not.toBe(tauriNotifier);
    expect(getNotifier()).toBe(browser);
    expect(globalThis.__mcToasts).toBeDefined();
  });
});
