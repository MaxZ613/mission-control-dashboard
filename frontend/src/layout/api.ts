import { useQuery, type QueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { getJson, putJson } from "@/api/client";
import { layoutsDocumentSchema, toWireLayout, type Layout, type LayoutsDocument } from "./schema";
import { useLayoutStore } from "./store";

/** The query that holds the backend's layouts document (`GET /api/layouts`). */
export const LAYOUTS_KEY = ["layouts"] as const;

const SAVE_TIMEOUT_MS = 15_000;

/** The longest the grid waits for `GET /api/layouts` on a start before it shows the presets. */
export const FIRST_PAINT_HOLD_MS = 1000;

/** `GET /api/layouts`, validated (shared by `useLayoutsSync` and edit mode's Done). */
export const fetchLayoutsDocument = (signal?: AbortSignal): Promise<LayoutsDocument> =>
  getJson("/api/layouts", layoutsDocumentSchema, signal === undefined ? {} : { signal });

/**
 * Loads `GET /api/layouts` once and merges it into the layout store (saved layouts override presets, `active` picks the
 * active layout). A backend that cannot answer leaves the presets as they are: the dashboard must work without it.
 *
 * Returns whether the grid may be drawn: true once the query has settled (an answer or a failure, which falls back to the
 * presets at once), or after `FIRST_PAINT_HOLD_MS` of waiting. Drawing earlier would show the cards at the preset's
 * positions and then move them to the saved ones.
 */
export function useLayoutsSync(): boolean {
  // Only the first answer is merged in. Later changes to the cached document are our own saves (layout management and
  // edit mode update the store first), and merging an older answer over a newer store state would undo it. The merge
  // happens inside the query function, so "the document is in the cache" always means "it is in the store too".
  const applied = useRef(false);
  const apply = (document: LayoutsDocument): void => {
    if (applied.current) return;
    applied.current = true;
    useLayoutStore.getState().applyDocument(document);
  };
  const { data, isPending } = useQuery({
    queryKey: LAYOUTS_KEY,
    queryFn: async ({ signal }) => {
      const document = await fetchLayoutsDocument(signal);
      apply(document);
      return document;
    },
    staleTime: Infinity,
  });
  useEffect(() => {
    if (data !== undefined) apply(data);
  });
  const [waited, setWaited] = useState(false);
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setWaited(true);
    }, FIRST_PAINT_HOLD_MS);
    return () => {
      window.clearTimeout(timer);
    };
  }, []);
  return !isPending || waited;
}

/** The document to save: the layouts (without their version, which the document carries) and which one is active. */
export function buildDocument(layouts: readonly Layout[], active: string | null): LayoutsDocument {
  return { version: 2, active, layouts: layouts.map(toWireLayout) };
}

/**
 * `PUT /api/layouts` (replaces the whole document), then the answer goes into the cache. Rejects with an `ApiError` and
 * leaves the cache alone when the server refuses it or cannot be reached; the next load shows what the server holds.
 * Nothing calls it until stage 2's edit mode (G2).
 */
export async function saveLayouts(client: QueryClient, document: LayoutsDocument): Promise<LayoutsDocument> {
  try {
    const saved = await putJson("/api/layouts", layoutsDocumentSchema, {
      body: document,
      timeoutMs: SAVE_TIMEOUT_MS,
    });
    client.setQueryData(LAYOUTS_KEY, saved);
    return saved;
  } catch (error: unknown) {
    // A timeout or a lost answer may still have been saved: never keep trusting the cached copy.
    void client.invalidateQueries({ queryKey: LAYOUTS_KEY });
    throw error;
  }
}
