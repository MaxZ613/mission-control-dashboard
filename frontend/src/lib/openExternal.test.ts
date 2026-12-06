import { clearMocks, mockIPC } from "@tauri-apps/api/mocks";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { resetReported } from "@/api/client";
import { externalLinkProps, isHttpUrl, openExternal, parseHttpUrl } from "./openExternal";

function setTauri(on: boolean) {
  Object.defineProperty(globalThis, "isTauri", { value: on, configurable: true, writable: true });
}

const BAD = [
  "javascript:alert(1)",
  "JaVaScRiPt:alert(1)",
  " javascript:alert(1)",
  "data:text/html,<b>x</b>",
  "file:///C:/Windows/win.ini",
  "ftp://example.com/x",
  "tauri://localhost",
  "mailto:a@example.com",
  "//example.com/path",
  "/relative/path",
  "example.com",
  "",
  "http://",
];

describe("openExternal", () => {
  let open: Mock;
  beforeEach(() => {
    open = vi.fn();
    vi.stubGlobal("open", open);
    resetReported();
  });
  afterEach(() => {
    clearMocks();
    setTauri(false);
    vi.unstubAllGlobals();
  });

  it("recognises http(s) only", () => {
    expect(isHttpUrl("https://example.com/a?b=1#c")).toBe(true);
    expect(isHttpUrl("HTTP://EXAMPLE.COM")).toBe(true);
    expect(parseHttpUrl("https://example.com")?.href).toBe("https://example.com/");
    for (const url of BAD) expect(isHttpUrl(url), url).toBe(false);
  });

  it("in a browser: window.open with _blank and noopener,noreferrer, on the normalised URL", async () => {
    await openExternal("https://example.com/story/1");
    expect(open).toHaveBeenCalledExactlyOnceWith(
      "https://example.com/story/1",
      "_blank",
      "noopener,noreferrer",
    );
  });

  it("in Tauri: the opener plugin command gets the URL, and window.open is not used", async () => {
    setTauri(true);
    const calls: { cmd: string; args: unknown }[] = [];
    mockIPC((cmd, args) => {
      calls.push({ cmd, args });
    });
    await openExternal("https://example.com/x");
    expect(calls).toHaveLength(1);
    expect(calls[0]?.cmd).toBe("plugin:opener|open_url");
    expect(calls[0]?.args).toMatchObject({ url: "https://example.com/x" });
    expect(open).not.toHaveBeenCalled();
  });

  it.each([false, true])(
    "refuses every non-http(s) URL and never calls an opener (tauri=%s)",
    async (tauri) => {
      setTauri(tauri);
      const ipc = vi.fn();
      mockIPC(ipc);
      const report: Mock<(path: string, issue: string) => void> = vi.fn();
      for (const url of BAD) await openExternal(url, report);
      expect(open).not.toHaveBeenCalled();
      expect(ipc).not.toHaveBeenCalled();
    },
  );

  it("reports a refusal once per scheme, without the URL itself", async () => {
    const report: Mock<(path: string, issue: string) => void> = vi.fn();
    await openExternal("javascript:alert('secret-token')", report);
    await openExternal("javascript:alert('other')", report);
    await openExternal("file:///x", report);
    expect(report).toHaveBeenCalledTimes(2);
    expect(JSON.stringify(report.mock.calls)).not.toMatch(/secret-token|alert/);
    expect(report.mock.calls.map((c: unknown[]) => c[0])).toEqual([
      "openExternal:javascript",
      "openExternal:file",
    ]);
  });

  it("a failing Tauri open is reported once and does not throw", async () => {
    setTauri(true);
    mockIPC(() => {
      throw new Error("denied");
    });
    const report: Mock<(path: string, issue: string) => void> = vi.fn();
    await expect(openExternal("https://example.com", report)).resolves.toBeUndefined();
    await openExternal("https://example.com", report);
    expect(report).toHaveBeenCalledTimes(1);
  });

  it("externalLinkProps: a real href, click prevents default and opens; non-http(s) and null give no link", () => {
    const props = externalLinkProps("https://example.com/a");
    expect(props?.href).toBe("https://example.com/a");
    const preventDefault = vi.fn();
    props?.onClick({ preventDefault });
    expect(preventDefault).toHaveBeenCalledOnce();
    expect(open).toHaveBeenCalledOnce();
    expect(externalLinkProps(null)).toBeNull();
    expect(externalLinkProps("javascript:alert(1)")).toBeNull();
  });
});

describe("openExternal details", () => {
  it("an unknown scheme is reported under the fixed key 'other'", async () => {
    resetReported();
    const report: Mock<(path: string, issue: string) => void> = vi.fn();
    await openExternal("x-weird-1://a", report);
    await openExternal("x-weird-2://b", report);
    expect(report).toHaveBeenCalledTimes(1);
    expect(report.mock.calls[0]?.[0]).toBe("openExternal:other");
  });

  it("a middle click is intercepted and opened; other buttons are left alone", () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    const props = externalLinkProps("https://example.com/m");
    const middle = vi.fn();
    props?.onAuxClick({ preventDefault: middle, button: 1 });
    expect(middle).toHaveBeenCalledOnce();
    expect(open).toHaveBeenCalledOnce();
    const right = vi.fn();
    props?.onAuxClick({ preventDefault: right, button: 2 });
    expect(right).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });
});
