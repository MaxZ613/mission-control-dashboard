import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { clearMocks, mockIPC } from "@tauri-apps/api/mocks";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BackendGate } from "@/api/BackendGate";
import { apiBase, initApiBase, resetApiBase } from "@/api/base";

describe("BackendGate", () => {
  afterEach(() => {
    clearMocks();
    Object.defineProperty(globalThis, "isTauri", { value: false, configurable: true, writable: true });
  });

  it("renders nothing until init resolves, then its children", async () => {
    resetApiBase();
    render(
      <BackendGate>
        <p>the app</p>
      </BackendGate>,
    );
    expect(screen.queryByText("the app")).not.toBeInTheDocument();
    expect(await screen.findByText("the app")).toBeInTheDocument();
    expect(apiBase()).toBe("http://127.0.0.1:8000");
  });

  it("a rejected get_api_base shows 'Backend could not start' with the text, and Retry asks again", async () => {
    resetApiBase();
    Object.defineProperty(globalThis, "isTauri", { value: true, configurable: true, writable: true });
    const invoke = vi.fn<(command: string) => string>();
    invoke.mockImplementationOnce(() => {
      // Tauri commands reject with a plain string, so that is what the mock throws.
      // eslint-disable-next-line @typescript-eslint/only-throw-error
      throw "backend exited with code 1 <b>not bold</b>";
    });
    invoke.mockImplementationOnce(() => "http://127.0.0.1:50123");
    mockIPC((command) => invoke(command));

    render(
      <BackendGate init={initApiBase}>
        <p>the app</p>
      </BackendGate>,
    );
    expect(await screen.findByRole("heading", { name: "Backend could not start" })).toBeInTheDocument();
    expect(screen.getByText("backend exited with code 1 <b>not bold</b>")).toBeInTheDocument(); // escaped, as text
    expect(invoke).toHaveBeenCalledTimes(1);

    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("the app")).toBeInTheDocument();
    expect(invoke).toHaveBeenCalledTimes(2);
    expect(apiBase()).toBe("http://127.0.0.1:50123");
  });

  it("shows a non-Error rejection as text too, and ignores an answer that arrives after unmount", async () => {
    const init = vi.fn<() => Promise<void>>().mockRejectedValue("plain string");
    const view = render(
      <BackendGate init={init}>
        <p>the app</p>
      </BackendGate>,
    );
    expect(await screen.findByText("plain string")).toBeInTheDocument();
    view.unmount();

    let settle: () => void = () => undefined;
    const slow = () =>
      new Promise<void>((resolve) => {
        settle = resolve;
      });
    const second = render(
      <BackendGate init={slow}>
        <p>late</p>
      </BackendGate>,
    );
    second.unmount();
    settle(); // must not set state on the unmounted gate (the console guard would fail the test)
    await Promise.resolve();
    expect(screen.queryByText("late")).not.toBeInTheDocument();
  });
});
