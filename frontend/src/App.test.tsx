import { act, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "@/App";
import { loadCapture } from "@/api/__fixtures__/load";
import { mockApi, renderApp, resetStores } from "@/shell/test-utils";

const systemBody = loadCapture("ok").streamEvents.find((e) => e.event === "system")?.data.body;

describe("App", () => {
  beforeEach(() => {
    resetStores();
    mockApi();
  });
  afterEach(() => {
    window.history.replaceState(null, "", "/");
  });

  it("is the shell: the navigation, the active layout's heading and the connection pill", async () => {
    renderApp(<App />);
    expect(screen.getByRole("navigation", { name: "Main" })).toBeInTheDocument();
    expect(await screen.findByRole("heading", { level: 1, name: "Overview" })).toBeInTheDocument();
    expect(await screen.findByText("All sources live")).toBeInTheDocument();
  });

  it("with ?debug=stream in development it shows each key's version and status from the stream", () => {
    window.history.replaceState(null, "", "/?debug=stream");
    const harness = renderApp(<App />);
    const readout = screen.getByTestId("stream-debug");
    expect(readout).toHaveTextContent("stream connecting");
    act(() => {
      harness.source().open();
      harness.source().send("system", { version: 7, available: true, body: systemBody, error: null });
    });
    expect(readout).toHaveTextContent("stream open");
    expect(readout).toHaveTextContent("system v7 ok");
    expect(readout).toHaveTextContent("weather v- loading");
  });

  it("has no read-out without the debug flag, or outside development", () => {
    const plain = renderApp(<App />);
    expect(screen.queryByTestId("stream-debug")).not.toBeInTheDocument();
    plain.unmount();
    window.history.replaceState(null, "", "/?debug=stream");
    vi.stubEnv("DEV", false);
    renderApp(<App />);
    expect(screen.queryByTestId("stream-debug")).not.toBeInTheDocument();
  });
});
