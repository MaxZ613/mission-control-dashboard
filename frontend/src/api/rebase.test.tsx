import { QueryClient } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import { createAppData, AppDataProvider, useRebase } from "@/api/AppData";
import { apiBase } from "@/api/base";
import { createQueryClient } from "@/api/DataProvider";
import { rebase } from "@/api/rebase";
import { createStream } from "@/api/stream";
import { useSource } from "@/api/useSource";
import { FakeEventSource } from "@/test/fake-event-source";

const makeStream = (url: string) => createStream({ url, EventSource: FakeEventSource });
const NEW = "http://127.0.0.1:50999";
const systemBody = loadCapture("ok").streamEvents.find((e) => e.event === "system")?.data.body;

describe("rebase(url)", () => {
  it("makes the new URL the base, closes the old stream, opens one on the new URL and invalidates every query", async () => {
    const queryClient = new QueryClient();
    const polled = vi.fn(() => Promise.resolve("data"));
    await queryClient.query({ queryKey: ["health"], queryFn: polled });
    const old = makeStream("http://127.0.0.1:8000/api/stream");
    const oldSource = FakeEventSource.latest;

    const fresh = rebase(NEW, { stream: old, queryClient, createStream: makeStream });

    expect(apiBase()).toBe(NEW);
    expect(oldSource.closed).toBe(true);
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(FakeEventSource.latest.url).toBe(`${NEW}/api/stream`);
    expect(FakeEventSource.latest.closed).toBe(false);
    expect(fresh).not.toBe(old);
    expect(queryClient.getQueryState(["health"])?.isInvalidated).toBe(true);
    fresh.close();
  });

  it.each([
    "http://evil.example.com:50999",
    "http://127.0.0.1:50999/path",
    "https://127.0.0.1:50999",
    "http://127.0.0.1:99999",
    "not a url",
  ])("refuses %s before changing anything", (url) => {
    const queryClient = new QueryClient();
    const old = makeStream("http://127.0.0.1:8000/api/stream");
    const create = vi.fn(makeStream);
    expect(() => rebase(url, { stream: old, queryClient, createStream: create })).toThrow(/Refused API base/);
    expect(apiBase()).toBe("http://127.0.0.1:8000");
    expect(FakeEventSource.latest.closed).toBe(false);
    expect(create).not.toHaveBeenCalled();
    old.close();
  });
});

function Reader() {
  const system = useSource("system");
  const move = useRebase();
  return (
    <>
      <p data-testid="state">{`${system.status} ${String(system.version ?? "-")}`}</p>
      <button
        type="button"
        onClick={() => {
          move(NEW);
        }}
      >
        move
      </button>
    </>
  );
}

describe("createAppData / AppDataProvider", () => {
  it("after a rebase every useSource reads the new stream (the old stream's events no longer arrive)", () => {
    const data = createAppData(createQueryClient(), makeStream);
    const first = FakeEventSource.latest;
    render(
      <AppDataProvider data={data}>
        <Reader />
      </AppDataProvider>,
    );
    act(() => {
      first.open();
      first.send("system", { version: 3, available: true, body: systemBody, error: null });
    });
    expect(screen.getByTestId("state")).toHaveTextContent("ok 3");

    act(() => {
      screen.getByRole("button", { name: "move" }).click();
    });
    const second = FakeEventSource.latest;
    expect(second).not.toBe(first);
    expect(second.url).toBe(`${NEW}/api/stream`);
    expect(screen.getByTestId("state")).toHaveTextContent("loading -");

    act(() => {
      first.send("system", { version: 9, available: true, body: systemBody, error: null }); // a closed source: ignored
    });
    expect(screen.getByTestId("state")).toHaveTextContent("loading -");
    act(() => {
      second.open();
      second.send("system", { version: 1, available: true, body: systemBody, error: null });
    });
    expect(screen.getByTestId("state")).toHaveTextContent("ok 1");
    data.getStream().close();
  });

  it("a refused URL throws from rebase and leaves the stream alone", () => {
    const data = createAppData(createQueryClient(), makeStream);
    const before = data.getStream();
    expect(() => {
      data.rebase("http://example.com:1");
    }).toThrow(/Refused/);
    expect(data.getStream()).toBe(before);
    before.close();
  });

  it("useRebase outside a provider is a harmless no-op", () => {
    function Lone() {
      useRebase()(NEW);
      return <p>ok</p>;
    }
    render(<Lone />);
    expect(screen.getByText("ok")).toBeInTheDocument();
  });

  it("unsubscribed listeners stop being called", () => {
    const data = createAppData(createQueryClient(), makeStream);
    const listener = vi.fn();
    const off = data.subscribe(listener);
    off();
    data.rebase(NEW);
    expect(listener).not.toHaveBeenCalled();
    data.getStream().close();
  });
});
