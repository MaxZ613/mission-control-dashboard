import type { QueryClient } from "@tanstack/react-query";
import { render, type RenderResult } from "@testing-library/react";
import type { ReactElement } from "react";
import { onTestFinished } from "vitest";
import { createQueryClient, DataProvider } from "@/api/DataProvider";
import { createStream, type Stream } from "@/api/stream";
import { FakeEventSource } from "./fake-event-source";

export interface DataHarness extends RenderResult {
  stream: Stream;
  queryClient: QueryClient;
  /** The fake connection behind `stream`. */
  source: FakeEventSource;
}

/** Renders `ui` inside a DataProvider whose stream runs on a FakeEventSource the test drives. */
export function renderWithData(ui: ReactElement, now: () => number = Date.now): DataHarness {
  const stream = createStream({ url: "http://127.0.0.1:8000/api/stream", EventSource: FakeEventSource, now });
  onTestFinished(() => {
    stream.close(); // no reconnect or grace timer may outlive the test
  });
  const queryClient = createQueryClient();
  const result = render(
    <DataProvider stream={stream} queryClient={queryClient}>
      {ui}
    </DataProvider>,
  );
  return { ...result, stream, queryClient, source: FakeEventSource.latest };
}
