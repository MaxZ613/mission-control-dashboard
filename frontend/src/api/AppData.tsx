import type { QueryClient } from "@tanstack/react-query";
import { createContext, useContext, useSyncExternalStore, type ReactNode } from "react";
import { apiBase } from "@/api/base";
import { DataProvider } from "@/api/DataProvider";
import { rebase } from "@/api/rebase";
import { createStream, type Stream } from "@/api/stream";

/** The app's one stream and one query client, with the ability to move the stream to a new backend URL. */
export interface AppData {
  queryClient: QueryClient;
  subscribe: (listener: () => void) => () => void;
  getStream: () => Stream;
  /** The backend restarted at `url` (`http://127.0.0.1:<port>`): see `rebase`. Throws, changing nothing, on a refused URL. */
  rebase: (url: string) => void;
}

/**
 * Created once by `main.tsx` after `initApiBase()` (a React render may run twice, so the stream is made here and not
 * inside a component). The first stream opens at once.
 */
export function createAppData(
  queryClient: QueryClient,
  makeStream: (url: string) => Stream = (url) => createStream({ url }),
): AppData {
  let stream = makeStream(`${apiBase()}/api/stream`);
  const listeners = new Set<() => void>();
  return {
    queryClient,
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    getStream: () => stream,
    rebase(url) {
      stream = rebase(url, { stream, queryClient, createStream: makeStream });
      for (const listener of listeners) listener();
    },
  };
}

const RebaseContext = createContext<((url: string) => void) | null>(null);

/** `DataProvider` for an `AppData`: when the stream is replaced, every `useSource` re-subscribes to the new one. */
export function AppDataProvider({ data, children }: { data: AppData; children: ReactNode }) {
  const stream = useSyncExternalStore(data.subscribe, data.getStream);
  return (
    <DataProvider stream={stream} queryClient={data.queryClient}>
      <RebaseContext value={data.rebase}>{children}</RebaseContext>
    </DataProvider>
  );
}

/** The function the Restart button calls with the sidecar's new base URL. Outside an `AppDataProvider` it is a no-op. */
export function useRebase(): (url: string) => void {
  const rebaseFn = useContext(RebaseContext);
  return rebaseFn ?? noop;
}

function noop(): void {
  return undefined;
}
