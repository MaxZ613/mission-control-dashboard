import { clearMocks, mockIPC } from "@tauri-apps/api/mocks";
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiBase, initApiBase, resetApiBase, setApiBase, validateApiBase } from "@/api/base";

function setTauri(on: boolean) {
  Object.defineProperty(globalThis, "isTauri", { value: on, configurable: true, writable: true });
}

describe("initApiBase / apiBase", () => {
  afterEach(() => {
    clearMocks();
    setTauri(false);
    vi.unstubAllEnvs();
  });

  it("apiBase() throws before init and returns the base after it", async () => {
    resetApiBase();
    expect(() => apiBase()).toThrow(/before initApiBase/);
    await initApiBase();
    expect(apiBase()).toBe("http://127.0.0.1:8000");
  });

  it("in a browser it reads VITE_API_BASE, and falls back to the default when it is unset or empty", async () => {
    vi.stubEnv("VITE_API_BASE", "http://127.0.0.1:8103");
    await initApiBase();
    expect(apiBase()).toBe("http://127.0.0.1:8103");
    vi.stubEnv("VITE_API_BASE", "");
    await initApiBase();
    expect(apiBase()).toBe("http://127.0.0.1:8000");
    vi.stubEnv("VITE_API_BASE", undefined);
    await initApiBase();
    expect(apiBase()).toBe("http://127.0.0.1:8000");
  });

  it("in Tauri it asks the get_api_base command (mocked IPC) and uses the answer", async () => {
    setTauri(true);
    const calls: string[] = [];
    mockIPC((command) => {
      calls.push(command);
      return "http://127.0.0.1:49152";
    });
    await initApiBase();
    expect(calls).toEqual(["get_api_base"]);
    expect(apiBase()).toBe("http://127.0.0.1:49152");
  });

  it("refuses a URL that is not a loopback base, and keeps the previous base", async () => {
    setApiBase("http://127.0.0.1:8000");
    for (const bad of [
      "https://127.0.0.1:8000",
      "http://evil.example:8000",
      "http://127.0.0.1:8000/",
      "http://127.0.0.1:8000/api",
      "http://127.0.0.1",
      "http://localhost:99999",
      "http://localhost:0",
      "http://127.0.0.1.evil.example:8000",
      "http://user@127.0.0.1:8000",
    ]) {
      vi.stubEnv("VITE_API_BASE", bad);
      await expect(initApiBase(), bad).rejects.toThrow(/Refused API base/);
    }
    expect(apiBase()).toBe("http://127.0.0.1:8000");
    expect(validateApiBase("http://localhost:5173")).toBe("http://localhost:5173");
    setTauri(true);
    mockIPC(() => 12345); // not even a string
    await expect(initApiBase()).rejects.toThrow(/Refused API base/);
    mockIPC(() => "http://attacker.example:1");
    await expect(initApiBase()).rejects.toThrow(/Refused API base/);
  });

  it("a rejected get_api_base becomes an Error carrying the backend's text (string rejections included)", async () => {
    setTauri(true);
    mockIPC(() => {
      // Tauri commands reject with a plain string, so that is what the mock throws.
      // eslint-disable-next-line @typescript-eslint/only-throw-error
      throw "sidecar exited with code 1";
    });
    await expect(initApiBase()).rejects.toThrow("sidecar exited with code 1");
    mockIPC(() => {
      throw new Error("odd");
    });
    await expect(initApiBase()).rejects.toThrow("The backend could not start.");
  });
});
