import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createContext, useContext, type ReactNode } from "react";
import type { Stream } from "@/api/stream";

const StreamContext = createContext<Stream | null>(null);

/** No window-focus refetching (polling is explicit, and a focus refetch would double it); a failed poll is not retried
 * (the next tick is the retry). */
export function createQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: { queries: { refetchOnWindowFocus: false, retry: false } },
  });
}

/** Makes the app's one stream and one query client available to `useSource` and friends. Both are created by the
 * caller (main.tsx once, tests per test), never inside a render. */
export function DataProvider({
  stream,
  queryClient,
  children,
}: {
  stream: Stream;
  queryClient: QueryClient;
  children: ReactNode;
}) {
  return (
    <QueryClientProvider client={queryClient}>
      <StreamContext value={stream}>{children}</StreamContext>
    </QueryClientProvider>
  );
}

export function useStream(): Stream {
  const stream = useContext(StreamContext);
  if (stream === null) throw new Error("useSource and friends need a <DataProvider>.");
  return stream;
}
