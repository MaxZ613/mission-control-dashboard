import { emit } from "@tauri-apps/api/event";
import { clearMocks, mockIPC } from "@tauri-apps/api/mocks";
import { afterEach, describe, expect, it, vi } from "vitest";
import { backendStatus, onBackendExited, restartBackend } from "@/api/backend";

function setTauri(on: boolean) {
  Object.defineProperty(globalThis, "isTauri", { value: on, configurable: true, writable: true });
}

describe("backend.ts", () => {
  afterEach(() => {
    clearMocks();
    setTauri(false);
  });

  it("in a browser: running, restart rejects, and the listener is a no-op", async () => {
    expect(await backendStatus()).toBe("running");
    await expect(restartBackend()).rejects.toThrow(/Tauri/);
    const unlisten = await onBackendExited(() => {
      throw new Error("never called");
    });
    expect(() => {
      unlisten();
    }).not.toThrow();
  });

  it("in Tauri: backend_status and restart_backend call their commands (mocked IPC)", async () => {
    setTauri(true);
    const seen: string[] = [];
    mockIPC((command) => {
      seen.push(command);
      return command === "backend_status" ? "starting" : "http://127.0.0.1:50000";
    });
    expect(await backendStatus()).toBe("starting");
    expect(await restartBackend()).toBe("http://127.0.0.1:50000");
    expect(seen).toEqual(["backend_status", "restart_backend"]);
  });

  it("in Tauri: backend-exited reaches the callback with its payload", async () => {
    setTauri(true);
    mockIPC(() => undefined, { shouldMockEvents: true });
    const callback = vi.fn();
    const unlisten = await onBackendExited(callback);
    await emit("backend-exited", { code: 3 });
    await emit("backend-exited", { code: null });
    expect(callback.mock.calls).toEqual([[{ code: 3 }], [{ code: null }]]);
    expect(unlisten).toBeTypeOf("function"); // calling it makes Tauri's mock warn about a missing callback id, so it is not called
  });
});
